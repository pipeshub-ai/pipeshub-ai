/**
 * Who may read an answer: the reader check every channel applies to every row it returns.
 *
 * An answer is made from its asker's own access, and its label lists everything its model calls were given.
 * A reader sees the answer only when they can open all of it now: every record and container in the label by
 * the same access check search uses, nobody's personal tool results but their own, the agents it used, the
 * chat uploads and projects it named, and every earlier answer it was given, at the version it was given. An
 * answer its asker shared with them, at the version shared, shows them its text alone, while they can use the agents the
 * share stays with and the earlier shares it counts on stand for them.
 *
 * Anything the check cannot settle hides the answer: a label that is missing, incomplete, of an unknown
 * version or no longer matching the stored text leaves it to its asker alone, and a check that cannot answer
 * hides it as unchecked. An answer written before labels existed keeps the per-record view readers of the
 * chat had before (`redactMessagesFor`) for those who could already read the chat when it was written; for
 * anyone added since, it is its asker's alone.
 *
 * The check runs once per reader per read: one access request for every id the page's labels and the closures of
 * their versions name, at most `READ_IDS_MAX` per request. A version's closure (`closure.ts`) holds what every
 * version behind it was given; it is kept beside the rows, so a read fetches it instead of walking those versions.
 */
import {
  LABEL_UNKNOWN_VERSION,
  labelContentHash,
  labelProblems,
  labelStateOf,
  runIdOfRow,
  type LabelState,
} from './label';
import {
  LEGACY_LABEL_VER,
  type AnswerProvenance,
  type LabelParent,
} from './label.types';
import {
  READER_REV,
  VerdictStore,
  epochDigestOf,
  verdictKey,
  type StoredVerdict,
} from './verdict-store';
import {
  kbEpochKey,
  principalEpochKey,
  readEpochs,
  type EpochSource,
} from './epochs';
import {
  CHAIN_MAX,
  PUB_ROWS_MAX,
  CLOSURE_IDS_MAX,
  SHARES_SEEN_MAX,
  Fold,
  type AskerPart,
  askerKey,
  closureFromStored,
  closureKey,
  isStoredClosure,
  mayBeBelow,
  shareId,
  storedClosure,
  type Closure,
  type ClosureStore,
  type ShareMarkRow,
  type StoredClosure,
  type VersionRef,
} from './closure';
import {
  ANSWER_DELETED,
  ANSWER_LOST,
  ANSWER_UNCONFIRMED,
  ANSWER_UNNAMED,
  REDACTED,
  beforeDeadline,
  agentReadsCheck,
  needsChatAgent,
  hasUnnamedResults,
  isEmptied,
  labelMayLack,
  historyForModel,
  isCopyOfAgents,
  newReadable,
  saysNoneUnnamed,
  reachedByMemory,
  readableRecordIds,
  redactMessagesFor,
  startsTurn,
  viewerOf,
  type Readable,
  type ViewerMessage,
  picksNotNamed,
  readsAsAgent,
} from '../../../utils/viewer-redaction';
import type { AppConfig } from '../../../../tokens_manager/config/config';
import { knowledgeLimitOf } from '../../../../../libs/context/request-context';
import {
  idOf,
  rowAuthorOf,
  SHARED_ANSWER,
} from '../../../../../libs/repositories/conversation/chat-files';
import { listsAllGiven } from '../../../../agent-harness/domain/sources-given';
import { splitQuotedSelection } from '../../../utils/quoted-selection';
import {
  asTyped,
  opensWithThreadText,
} from '../../../../../libs/utils/thread-text';
import {
  allItRead,
  filesBehindEarlier,
} from '../../../../agent-harness/domain/sources-read';
import {
  afterLastInput,
  finishedReplies,
  isTakenInput,
} from '../../../utils/finished-replies';
import { conversationExtensions } from '../conversation-extensions';
import { getConversationRepository } from '../../../../../libs/repositories/conversation';
import { Logger } from '../../../../../libs/services/logger.service';
import {
  appliedFiltersFor,
  namedByAsker,
} from '../../../../../libs/utils/applied-filters';

const logger = Logger.getInstance({ service: 'Reader Check' });

export { idOf, READER_REV, rowAuthorOf };

const messageOf = (error: unknown): string =>
  error instanceof Error ? error.message : String(error);

/**
 * Warns once per outage that the closure store did not answer. Every read still judges right without it, making the
 * closures it needs from the labels, only slower; so one line says the store is down, not one per read. Any call the
 * store answers ends the outage.
 */
class ClosureStoreOutage {
  private open = false;

  failed(call: 'get' | 'put' | 'shares', orgId: string, error: unknown): void {
    if (this.open) return;
    this.open = true;
    logger.warn(
      'The answer closure store did not answer; reads make the closures they need from the labels until it does',
      { call, orgId, error: messageOf(error) },
    );
  }

  answered(): void {
    if (!this.open) return;
    this.open = false;
    logger.info('The answer closure store answers again');
  }

  reset(): void {
    this.open = false;
  }
}

const closureStoreOutage = new ClosureStoreOutage();

// ---- the contract -------------------------------------------------------------------------------------

export type Verdict = 'visible' | 'consented' | 'hidden' | 'unchecked';

export type HiddenReason =
  | 'sources'
  | 'unnamed'
  | 'personal'
  | 'parent'
  | 'agent'
  | 'label_stale'
  | 'label_unknown_version'
  | 'label_incomplete'
  | 'label_missing'
  | 'check_failed'
  | 'deleted';

export interface RowVerdict {
  verdict: Verdict;
  reason?: HiddenReason;
  /** Epoch milliseconds: until when the verdict may be relied on. */
  validUntil: number;
  /**
   * What a shown answer was shown by: its label (`label`), being the reader's own with no label to rely on
   * (`asker`), or having been written before labels for a reader of the chat from then (`before_labels`). The
   * last two still pass the per-record view.
   */
  basis?: 'label' | 'asker' | 'before_labels';
  /**
   * The reader's own answer, shown to them only by that rule while its label hides it for something it was built on
   * that they no longer reach (`parent`: a share it built on was stopped, say). Their model reads it only when they
   * reply to it, as an answer someone else in the chat can't see (`includableRows`). Set on a verdict judged now;
   * never stored.
   */
  askerOnly?: true;
  /**
   * The reader's own answer, shown to them only by that rule while its label, judged now, hides it for anything but
   * what it was built on: a source they can no longer open (access revoked, a team or group left, its collection
   * unshared, its connector gone), a personal tool, an agent, or a label that cannot be relied on. (A record deleted
   * since hides nothing from its asker: the label lets it through.) Their model is given none of it, not even when they
   * reply to it, nor any card of its run: a call held on such a card finds no row to carry on, so approving it runs
   * nothing (`access_lost`). Set on a verdict judged now; never stored.
   */
  askerLost?: true;
  /**
   * A question that answers a card, read by anyone but its author: the question shows, in the form its author's words
   * have, and the card's words in it do not (`withheldCardAnswer`).
   */
  cardWithheld?: true;
  /**
   * Not the reader's at all, not even that it is there (`agentUsersOnlyOf`): its turn is built on an agent's own work
   * that they can't use. Read as hidden by whatever asks only whether a row shows; a list leaves it out (`withoutAbsent`).
   */
  absent?: true;
  /**
   * Shown but for what a service agent read as itself, which it can't open now, or which could not be checked
   * (`agentReadsCheck`): it shows again once the agent can. `basis` is then what it was shown by. Never stored.
   */
  agentLost?: true;
}

/**
 * The identity of a read made for someone who is not the one asking: a service asks whether they may open a file, or a
 * share's check what its sharer may use. An agent rule is asked as that person, never as whoever made the request.
 */
export const ON_BEHALF_OF_READER: unique symbol = Symbol(
  'on behalf of the reader',
);

/** Who is reading. */
export interface Reader {
  userId: string;
  orgId: string;
  /** A person with no account (a Slack user's stand-in): in no permission graph, but their own personal results are theirs. */
  servicePrincipal?: boolean;
  /** Reads the chat now (passed its read guard, or is the sender of a turn in it). Required for any consent to cover them. */
  member?: boolean;
  /** When the reader's current membership began, in `memberSinceOf`'s form; a share with them names it. */
  memberSince?: string;
  /** The chat's team rows now (`teamWaysOf`): a share with them as a team member needs one it recorded still there. */
  teamWays?: readonly string[];
  /**
   * What the agent check calls out as: the inbound request's identity, or `ON_BEHALF_OF_READER`; without one an agent
   * rule cannot be settled.
   */
  identity?: unknown;
  /**
   * Stands for every member of the chat read at once (`everyMemberOf`), as its weakest one: in it only by its newest
   * way in, the asker of nothing, and able to open, use or read nothing of their own (no record, agent, other chat or
   * project). Each of these only ever adds to what a reader is shown, so what this reader is shown, every member is.
   * It asks no service anything, and no verdict of it is stored.
   */
  everyMember?: true;
}

/** The reader that stands for every member of a chat (`Reader.everyMember`); its id is no one's. */
export const everyMemberOf = (orgId: string): Reader => ({
  userId: '',
  orgId,
  member: true,
  everyMember: true,
});

/** A row as the check reads it. Label fields are read from the store when the row does not carry them. */
export interface ReaderRow {
  _id?: unknown;
  sessionId?: unknown;
  orgId?: unknown;
  seq?: unknown;
  messageType?: unknown;
  requestedBy?: unknown;
  authorUserId?: unknown;
  /** Who sent a collaborator's turn the harness wrote. */
  senderId?: unknown;
  runId?: unknown;
  labelVer?: unknown;
  provenance?: unknown;
  labelHistory?: unknown;
  /** What its run's tools read (`SourcesRead`): for a reader who did not ask, it, the steps and the label must all allow it. */
  sourcesRead?: unknown;
  content?: unknown;
  parts?: unknown;
  createdAt?: unknown;
  consent?: unknown;
  consentTo?: unknown;
  sharedFrom?: unknown;
  respondingAgentKey?: unknown;
  removedAt?: unknown;
  /** A shared copy taken out of its chat: what it was made from, and the copy that took its place. */
  removedFrom?: unknown;
  again?: unknown;
  replyTo?: unknown;
  inReplyTo?: unknown;
  /** A question that answers a card: the card it was bound to when it was sent. */
  answersCard?: unknown;
  /** The agents the row is kept to the users of (`agentUsersOnlyOf`). */
  agentUsersOnly?: unknown;
  /**
   * An answer to a question asked in a thread (`own`), or one given after such a question in the chat (`after`);
   * `unread`: the read that says so failed. No store holds it: `VisibilityDeps.labels` sets it on what it read.
   */
  threadText?: 'own' | 'after' | 'unread';
  /** What the earlier answers its run was given used (`sources-given.ts`). */
  sourcesGiven?: unknown;
}

/** The chat being read: who owns it and who it is shared with. */
export interface ReaderSession {
  _id?: unknown;
  orgId?: unknown;
  userId?: unknown;
  sharedWith?: unknown;
  projectId?: unknown;
  projectVisibility?: unknown;
  agentKey?: unknown;
  parentId?: unknown;
  agentRoomId?: unknown;
  aclVersion?: unknown;
  audienceEpoch?: unknown;
  /** When the chat first took on the privacy rules as a group chat; absent on a chat no such build has served. */
  privacyStampedAt?: unknown;
  /** When the chat last became visible to its project; absent while it is not, and on a change no build recorded. */
  projectVisibleAt?: unknown;
}

/** What the access request said: the ids the reader may open, the ids that are deleted, and until when. */
export interface ReadableAnswer {
  readable: ReadonlySet<string>;
  /** Ids asked and settled, readable or not; anything else could not be checked. */
  asked: ReadonlySet<string>;
  /** Asked ids whose record is gone or deleted: not readable, and said apart so a hidden answer can say why. */
  deleted: ReadonlySet<string>;
  /** Asked ids they can't open that are published to them now: they count for the reader's own answers alone. */
  published?: ReadonlySet<string>;
  /** Asked ids they can't open of which it could not be read whether they are published to them. */
  publishedUnread?: ReadonlySet<string>;
  failed: boolean;
  validUntil: number;
}

/**
 * Whether a reader may read a project a label names: `deleted` when it is gone or deleted, for anyone; undefined when it
 * cannot be said now.
 */
export type ProjectRead = boolean | 'deleted' | undefined;

export interface VisibilityDeps {
  /**
   * One access request per reader for these ids; never throws (a failure is `failed`). With `placeholders`, a
   * placeholder folder the reader may browse counts as readable: `known` is then not shared with a check without it.
   */
  readable(
    reader: Reader,
    ids: readonly string[],
    timeoutMs: number,
    known?: Readable,
    appConfig?: AppConfig,
    placeholders?: boolean,
  ): Promise<ReadableAnswer>;
  /** Stored rows by id with their label fields, in any chat of the org; removed rows included. */
  labels(
    orgId: string,
    rowIds: readonly string[],
  ): Promise<ReadonlyMap<string, ReaderRow>>;
  /**
   * The answers and errors of these chats that one of `runIds` wrote, at their current version or an archived one, with
   * their label fields; removed rows included. A row of another run may come back; it is not taken.
   * A build that sets `threadText` in `labels` sets it on these rows too: they are not read through `labels` again.
   */
  runs(
    orgId: string,
    sessionIds: readonly string[],
    runIds: readonly string[],
  ): Promise<readonly ReaderRow[]>;
  /**
   * Whether the reader may use an agent; undefined when it cannot be said now. `chats`: the chats the read happens in,
   * when it knows them, for an answer that depends on where the agent's work is read.
   */
  canUseAgent(
    reader: Reader,
    agentKey: string,
    chats?: ReadonlySet<string>,
  ): Promise<boolean | undefined>;
  /** Whether the reader may read a chat; undefined when it cannot be said now. */
  canReadConversation(
    reader: Reader,
    conversationId: string,
  ): Promise<boolean | undefined>;
  /**
   * Whether the reader may read a project, or `deleted` when it is gone or deleted, whoever asks: only an asker reads
   * past it, in her own answers, as past a deleted record. Undefined when it cannot be said now.
   */
  canReadProject(reader: Reader, projectId: string): Promise<ProjectRead>;
  /**
   * Whether an agent runs on a service account now, bound or not, by its own record, asked as the reader; undefined
   * when it cannot be said now.
   */
  isServiceAgent(
    reader: Reader,
    agentKey: string,
  ): Promise<boolean | undefined>;
  /**
   * Whether an agent has a skill now that the reader can't open by themself, by its own record, asked as the reader;
   * undefined when it cannot be said now.
   */
  hasClosedSkill(
    reader: Reader,
    agentKey: string,
  ): Promise<boolean | undefined>;
  /**
   * Whether the reader owns an agent, by their own grant to it, asked as them; undefined when it cannot be said now.
   * Its owner chose who may use it, so a file its run made may go from them to anyone (`widenOK`, outside the chat).
   */
  ownsAgent(reader: Reader, agentKey: string): Promise<boolean | undefined>;
  /** An answer's text as a share shows it: no record ids, links, text fragments or images. */
  sharedText(content: string): string;
  /**
   * When the privacy rules started (epoch ms): the time this build first served, as its boot stamp records it, or
   * undefined while that is not recorded. Who could read a chat before then reads its answers from before labels as
   * they always did.
   */
  switchAt(orgId: string): Promise<number | undefined>;
  /**
   * Whether the org's answers are judged by their labels. When not (the default), every reader keeps the per-record
   * view a shared chat has always had.
   */
  labelRule(orgId: string): Promise<boolean>;
  /**
   * Whether another person's answer is judged by its label (the default). When not, it passes the per-record view as an
   * answer from before labels does, whatever its label says it used or built on: shown while the reader can open every
   * record it cited and read. A stale or unknown-version label still hides it.
   */
  strictLabels(orgId: string): Promise<boolean>;
  /**
   * Of a chat's answers its sender's model would be given, the ids everyone who reads the chat sees; undefined where it
   * can't be told (a chat nobody else reads). Left out, every such answer goes as before.
   */
  seenByAll?(
    sender: Reader,
    session: ReaderSession | undefined,
    rows: ReadonlyArray<ReaderRow & Plain>,
  ): Promise<ReadonlySet<string> | undefined>;
  /** Where the permission epochs are; none means verdicts are never stored. */
  epochs?: EpochSource;
  /** Where closures are kept; none means every read makes the closures it needs from the labels. */
  closures?: ClosureStore;
  /**
   * Each chat's audience epoch as stored now, by id: a share of any of its answers, and a share's end, move it on. A
   * chat left out has none. A read that fails leaves no verdict stored or served.
   */
  audiences(
    orgId: string,
    chatIds: readonly string[],
  ): Promise<ReadonlyMap<string, number>>;
  store: VerdictStore;
  now(): number;
  /**
   * Chats by id, of the org: for an answer from before labels that a label names and that sits in another chat
   * than the one read (a private thread's room), who owns it, who it is shared with and since when, and when it
   * took on the privacy rules. A chat left out is judged for no one but its rows' askers.
   */
  chats(
    orgId: string,
    ids: readonly string[],
  ): Promise<ReadonlyMap<string, ReaderSession>>;
  /**
   * Where `reader`'s view of `session` starts, when they were added to read it only from then on (`JoinCut`); none when
   * they read the whole chat. Unset, as by default: everyone reads the whole chat.
   */
  joinCut?(
    reader: Reader,
    session: ReaderSession,
  ): Promise<JoinCut | undefined>;
  /** A chat's rows up to place `seq`, newest first, at most `limit`, with their sources: an earlier answer's turn. */
  rowsUpTo(
    orgId: string,
    sessionId: string,
    seq: number,
    limit: number,
  ): Promise<ReaderRow[]>;
  /** Rows as the per-record view gives them to the reader: an answer it withholds carries `answerHidden`. */
  perRecordView(
    reader: Reader,
    rows: readonly ReaderRow[],
    ownerId: string | undefined,
    opts: {
      known?: Readable;
      timeoutMs: number;
      leadUnknown: boolean;
      appConfig?: AppConfig;
      /** The agent whose chat the rows are (`RedactOptions.agentKey`). */
      agentKey?: string;
    },
  ): Promise<ReaderRow[]>;
}

/**
 * Where a reader's view of a chat starts: `from` (epoch ms), before which no row is theirs (`markBeforeJoin`) but their
 * own, the line that added them, and `keep`: rows shared with them since, and their turns' questions, by id.
 */
export interface JoinCut {
  from: number;
  keep: ReadonlySet<string>;
}

// ---- configuration -------------------------------------------------------------------------------------

/** The longest a verdict is relied on, whatever else allows, so the longest a revoked access may still show. */
export const VERDICT_TTL_MS = 30_000;
/** An unchecked verdict is retried this soon. */
export const UNCHECKED_TTL_MS = 5_000;
/** Ids one access request may carry. */
export const READ_IDS_MAX = 10_000;
/** Earlier versions followed, at most, behind any one row; a deeper chain hides. */
const MAX_PARENT_DEPTH = 32;
/** Rows read to judge one page, at most; past it, what is left hides. */
const MAX_JUDGED_ROWS = 2_000;
/**
 * Rows a read may read to make the closures it needs and that were never stored, at most; past it the read falls back
 * to the walk, which hides what it cannot reach.
 */
const CLOSURE_ROWS_MAX = 5_000;
/** Rounds of shared versions and file writers followed from a page, at most; past it the read falls back to the walk. */
const CLOSURE_ROUNDS_MAX = 16;
/** Rows read before the oldest answer from before labels a page builds on, so its turn's question is in the read. */
const LEGACY_TURN_LEAD = 20;
/** Rows of one chat read for those answers' turns, at most; an answer whose turn is past it stays unchecked. */
const LEGACY_ROWS_MAX = 400;
/**
 * A read's access check gives up after this, unless the channel sets its own. The query service answers a check
 * within its own budget (`RECORD_ACCESS_BUDGET_SECONDS`, 5 s) or says it cannot; a shorter wait here gives up on
 * checks it would have answered, and every answer that cites a record is then hidden as unconfirmed.
 */
export const DEFAULT_CHECK_TIMEOUT_MS = 5_500;

let appConfigOf: (() => AppConfig | undefined) | undefined;

const failedAnswer = (now: number): ReadableAnswer => ({
  readable: new Set(),
  asked: new Set(),
  deleted: new Set(),
  failed: true,
  validUntil: now + UNCHECKED_TTL_MS,
});

const defaultDeps = (): VisibilityDeps => ({
  readable: async (reader, ids, timeoutMs, known, given, placeholders) => {
    const appConfig = given ?? appConfigOf?.();
    if (!appConfig) return failedAnswer(Date.now());
    const settled = known ?? newReadable();
    const out = await readableRecordIds(
      appConfig,
      reader,
      [...ids],
      [],
      settled,
      timeoutMs,
      {},
      placeholders,
    );
    return readableFrom(out, ids);
  },
  labels: (orgId, rowIds) =>
    getConversationRepository().listMessageLabels(orgId, [...rowIds]),
  runs: (orgId, sessionIds, runIds) =>
    getConversationRepository().listMessagesOfRuns(
      orgId,
      [...sessionIds],
      [...runIds],
    ),
  canUseAgent: () => Promise.resolve(undefined),
  canReadConversation: () => Promise.resolve(undefined),
  canReadProject: () => Promise.resolve(undefined),
  isServiceAgent: () => Promise.resolve(undefined),
  hasClosedSkill: () => Promise.resolve(undefined),
  ownsAgent: () => Promise.resolve(undefined),
  sharedText: () => '',
  switchAt: () => Promise.resolve(undefined),
  labelRule: () => Promise.resolve(false),
  strictLabels: () => Promise.resolve(true),
  // The edition that keeps verdicts wires one read of every chat (`ChatAccessLoader.audienceEpochs`); without it,
  // nothing is stored.
  audiences: () =>
    Promise.reject(
      new Error('no audience epochs are wired: verdicts are not stored'),
    ),
  store: new VerdictStore(),
  now: Date.now,
  chats: async (orgId, ids) => {
    const repo = getConversationRepository();
    const out = new Map<string, ReaderSession>();
    await Promise.all(
      ids.map(async (id) => {
        const chat = await repo.findById(id);
        if (chat && idOf(chat.orgId) === orgId) {
          out.set(id, chat);
        }
      }),
    );
    return out;
  },
  rowsUpTo: async (orgId, sessionId, seq, limit) =>
    (
      await getConversationRepository().listMessages(sessionId, {
        orgId,
        maxSeq: seq,
        order: 'desc',
        limit,
        withCitations: true,
      })
    ).map((row) => row.dto as unknown as ReaderRow),
  perRecordView: async (reader, rows, ownerId, opts) =>
    await redactMessagesFor(
      (opts.appConfig ?? appConfigOf?.()) as AppConfig,
      reader,
      rows as unknown as ViewerMessage[],
      // A collaborator's turn the harness stored names them by `senderId` alone: theirs, not the owner's.
      (m) => rowAuthorOf(m as ReaderRow, turnOwnerOf(m as ReaderRow, ownerId)),
      {
        known: opts.known,
        timeoutMs: opts.timeoutMs,
        leadUnknown: opts.leadUnknown,
        agentKey: opts.agentKey,
      },
    ),
});

/** Ids the closures this process keeps in memory may hold together; past it the least recently used go. */
const CLOSURE_CACHE_IDS = 200_000;

/**
 * Closures this process read from the store or stored, by org and key: the reads of one chat share them. Never
 * changed once kept; each read still checks a kept closure against the shares of its chats.
 */
class ClosureCache {
  private readonly entries = new Map<
    string,
    { closure: Closure; stored: StoredClosure; size: number }
  >();
  private total = 0;

  constructor(private readonly max: number) {}

  get(
    orgId: string,
    key: string,
  ): { closure: Closure; stored: StoredClosure } | undefined {
    const k = `${orgId}:${key}`;
    const entry = this.entries.get(k);
    if (!entry) return undefined;
    this.entries.delete(k);
    this.entries.set(k, entry);
    return { closure: entry.closure, stored: entry.stored };
  }

  set(
    orgId: string,
    key: string,
    closure: Closure,
    stored: StoredClosure,
  ): void {
    const k = `${orgId}:${key}`;
    this.drop(orgId, key);
    const size = 1 + closure.weight;
    if (size > this.max) return;
    this.entries.set(k, { closure, stored, size });
    this.total += size;
    while (this.total > this.max) {
      const oldest = this.entries.keys().next().value;
      if (oldest === undefined) break;
      this.total -= this.entries.get(oldest)?.size ?? 0;
      this.entries.delete(oldest);
    }
  }

  drop(orgId: string, key: string): void {
    const k = `${orgId}:${key}`;
    const entry = this.entries.get(k);
    if (!entry) return;
    this.total -= entry.size;
    this.entries.delete(k);
  }

  clear(): void {
    this.entries.clear();
    this.total = 0;
  }
}

const closureCache = new ClosureCache(CLOSURE_CACHE_IDS);
/** Closures a read of this process is making now, by org and key: another read that needs one waits for it. */
const closuresBeingMade = new Map<string, Promise<void>>();

let configured: VisibilityDeps = defaultDeps();

/**
 * Wired once at start: the access request's endpoint, and the edition's agent, chat and project checks. A check
 * left unwired cannot be settled, so a rule that needs it hides.
 */
export function configureVisibility(
  next: Partial<VisibilityDeps> & { appConfig?: () => AppConfig | undefined },
): void {
  const { appConfig, ...deps } = next;
  if (appConfig) appConfigOf = appConfig;
  configured = { ...configured, ...deps };
}

/** Closures kept by the conversation repository: its own collection, beside the rows, never returned to a client. */
export const repositoryClosureStore = (): ClosureStore => ({
  get: async (orgId, keys) => {
    const docs = await getConversationRepository().listAnswerClosures(orgId, [
      ...keys,
    ]);
    // A document that is not a closure as this build stores them (another build's, or damaged) is left out: the read
    // makes that closure again, and its write replaces the document.
    const out = new Map<string, StoredClosure>();
    for (const [key, doc] of docs) if (isStoredClosure(doc)) out.set(key, doc);
    return out;
  },
  put: (orgId, closures) =>
    getConversationRepository().saveAnswerClosures(orgId, [...closures]),
  shares: (orgId, sessionIds) =>
    getConversationRepository().listShareMarks(orgId, [...sessionIds]),
});

/** Back to the unwired defaults (tests). */
export function resetVisibility(): void {
  appConfigOf = undefined;
  closureCache.clear();
  closuresBeingMade.clear();
  closureStoreOutage.reset();
  configured = defaultDeps();
}

export const visibilityDeps = (): VisibilityDeps => configured;

/** What `readableRecordIds` settled, as the check reads it. */
export const readableFrom = (
  out: Readable,
  ids: readonly string[],
): ReadableAnswer => {
  const asked = new Set<string>();
  for (const id of ids) if (out.asked.has(`i:${id}`)) asked.add(id);
  return {
    readable: out.ids,
    asked,
    deleted: out.deleted ?? new Set(),
    published: out.published ?? new Set(),
    publishedUnread: out.publishedUnread ?? new Set(),
    failed: out.failed === true && ids.some((id) => !asked.has(id)),
    validUntil: out.validUntil ?? Date.now() + VERDICT_TTL_MS,
  };
};

// ---- rows ------------------------------------------------------------------------------------------------

type Plain = Record<string, unknown>;

const isPlain = (value: unknown): value is Plain =>
  value !== null && typeof value === 'object' && !Array.isArray(value);

const LABELLED = new Set(['bot_response', 'error']);
const HUMAN = new Set(['user_query', 'note', 'system', 'feedback']);

const isLabelledType = (row: ReaderRow): boolean =>
  typeof row.messageType === 'string' && LABELLED.has(row.messageType);

/** The run that wrote a row: stamped on it, or named by its own steps on a row saved without a lease. */
const runOf = (row: ReaderRow): string | undefined => runIdOfRow(row);

/** The card a question answers, as it was bound when sent. */
const answeredCardOf = (row: ReaderRow): string | undefined =>
  row.messageType === 'user_query' ? idOf(row.answersCard) : undefined;

/**
 * A question in the form the app answers a card with, stored before the card was recorded with it. Read as Python
 * reads it (`SELECTIONS_TEXT`): picks that open with a control character Python strips are still picks.
 */
const isUnboundCardAnswer = (row: ReaderRow): boolean =>
  row.messageType === 'user_query' &&
  row.answersCard == null &&
  typeof row.content === 'string' &&
  SELECTIONS_TEXT.test(row.content);

/**
 * The words the app answers a card with: a question card's picks (`User selections:`), or an approval card's decision
 * (`Tool approval: allow` or `deny`, `APPROVAL_ANSWER_TEXT`). Python reads them after `str.lstrip()`, whose
 * whitespace also covers \x1c-\x1f and \x85.
 */
const CARD_ANSWER_TEXT =
  // eslint-disable-next-line no-control-regex -- matching those characters is the point
  /^[\s\x1c-\x1f\x85]*(?:User selections:|Tool approval:[\s\x1c-\x1f\x85]*(?:allow|deny)[\s\x1c-\x1f\x85]*$)/u;

/**
 * Whether a row answers a card: a question bound to the card it answers, or one in the words the app answers a card
 * with. Its words are the card's, which only those who may read the card read (a question card's are model text made
 * from its run's inputs), so nothing quotes them: no reply, which every member reads, and no quote to a model.
 */
export const answersACard = (row: {
  messageType?: unknown;
  answersCard?: unknown;
  content?: unknown;
}): boolean =>
  row.messageType === 'user_query' &&
  (row.answersCard != null ||
    (typeof row.content === 'string' && CARD_ANSWER_TEXT.test(row.content)));

/** What anyone but its author gets of a question that answers a card: that it was answered, never with what. */
export const CARD_ANSWER_WITHHELD = 'Answered a question from the assistant.';

/**
 * The same, in the form the app answers a question card with: the app joins it to its question's turn, as it does for
 * its author, and a card the reader may see reads as answered, with no line that says what was picked.
 */
export const CARD_PICKS_WITHHELD = `User selections:\n${CARD_ANSWER_WITHHELD}`;

/**
 * And of an approval card's answer: still in the form the app answers an approval card with, so what the answer carried
 * on joins the card's row, with no word of the decision.
 */
export const APPROVAL_DECISION_WITHHELD = `Tool approval:\n${CARD_ANSWER_WITHHELD}`;

/** The app's answer to a question card, as Python reads it (`CARD_ANSWER_TEXT`). */
const SELECTIONS_TEXT =
  // eslint-disable-next-line no-control-regex -- matching those characters is the point
  /^[\s\x1c-\x1f\x85]*User selections:/u;

/** The opening of the app's answer to an approval card, as Python reads it (`CARD_ANSWER_TEXT`). */
const APPROVAL_TEXT =
  // eslint-disable-next-line no-control-regex -- matching those characters is the point
  /^[\s\x1c-\x1f\x85]*Tool approval:/u;

/**
 * The whole of the app's answer to an approval card: the opening and its decision, nothing else (the app sends
 * `Tool approval: allow` or `deny`, and the route accepts no other decision). A person's own words that only open
 * the same way are theirs, read as any question is.
 */
const APPROVAL_ANSWER_TEXT =
  // eslint-disable-next-line no-control-regex -- matching those characters is the point
  /^[\s\x1c-\x1f\x85]*Tool approval:[\s\x1c-\x1f\x85]*(?:allow|deny)[\s\x1c-\x1f\x85]*$/u;

/**
 * An answer to an approval card, as the app stores it: its decision alone, bound to no card (`bindApproval` keeps the
 * card's row on the request only).
 */
const isApprovalAnswer = (row: ReaderRow): boolean =>
  row.messageType === 'user_query' &&
  typeof row.content === 'string' &&
  APPROVAL_ANSWER_TEXT.test(row.content);

/**
 * What a reader other than its author gets of an answer to a card: the form its author's words have, with nothing they
 * said in it. So the app joins it where it joins its author's: an approval's answer to the card's row, and a question
 * card's to the turn of the question the card was asked in. That holds whether or not the reader may see the card: to
 * one who may not, the card's row is hidden, and the turn reads as one question. Any other words bound to a card are a
 * turn of their own for their author too, and read as one.
 */
export const withheldCardAnswer = <T extends object>(row: T): T => {
  const r = row as Plain;
  const text = typeof r.content === 'string' ? r.content : '';
  const content = APPROVAL_TEXT.test(text)
    ? APPROVAL_DECISION_WITHHELD
    : SELECTIONS_TEXT.test(text)
      ? CARD_PICKS_WITHHELD
      : CARD_ANSWER_WITHHELD;
  const view: Plain = { ...r, content };
  return view as T;
};

/** What every other person's model gets of an answer to a card: that it was answered, never with what. */
const cardAnswerForModel = <T extends object>(row: T): T => {
  const view: Plain = { ...(row as Plain), content: CARD_ANSWER_WITHHELD };
  return view as T;
};

/**
 * Whether `row` is a person's own words that every reader of the chat `room` reads, so that a share there of an answer
 * given them shows nobody anything they don't read already: a question or a note of that chat itself (not of one of its
 * threads), there now, withholding nothing from its readers. So none that answers a card, by its binding or its form
 * (it holds the card's words, which only who may see the card reads), and none that opens with a quoted excerpt (only
 * its author reads that). An answer is given such a row only as the words a reply quotes of it, every one of them the
 * row's own.
 */
const readByTheRoom = (row: ReaderRow, room: string | undefined): boolean =>
  (row.messageType === 'note' || row.messageType === 'user_query') &&
  room !== undefined &&
  idOf(row.sessionId) === room &&
  row.removedAt == null &&
  typeof row.content === 'string' &&
  !splitQuotedSelection(row.content).quoted &&
  !(
    row.messageType === 'user_query' &&
    (row.answersCard != null || CARD_ANSWER_TEXT.test(row.content))
  );

const versionOf = (row: ReaderRow): string =>
  typeof row.labelVer === 'string' && row.labelVer !== ''
    ? row.labelVer
    : LEGACY_LABEL_VER;

/**
 * An answer its asker stopped before its label came: the text so far is kept at a version of its own, with no label
 * to say what it was made from. Its status is the row's as its caller read it: the label store does not keep it.
 */
const stoppedBeforeLabel = (row: ReaderRow & { status?: unknown }): boolean =>
  row.status === 'stopped' && labelStateOf(row) === 'missing';

/** The run that wrote the file a parent names, when the parent is a file that names its run. */
const writingRunOf = (parent: Plain): string | undefined =>
  parent.id === '' &&
  typeof parent.artifactId === 'string' &&
  parent.artifactId !== '' &&
  typeof parent.runId === 'string' &&
  parent.runId !== ''
    ? parent.runId
    : undefined;

/** A file saved before the rules that a parent names with no run: its chat, and when the version read was written. */
interface LegacyFile {
  chatId: string;
  artifactId: string;
  writtenAt: number;
}

/** The parent as such a file, when its record said which chat it belongs to and when that version was written. */
const legacyFileOf = (parent: unknown): LegacyFile | undefined => {
  if (
    !isPlain(parent) ||
    parent.id !== '' ||
    writingRunOf(parent) !== undefined
  )
    return undefined;
  const { artifactId, conversationId, writtenAt } = parent;
  return typeof artifactId === 'string' &&
    artifactId !== '' &&
    typeof conversationId === 'string' &&
    conversationId !== '' &&
    typeof writtenAt === 'number' &&
    writtenAt > 0
    ? { chatId: conversationId, artifactId, writtenAt }
    : undefined;
};

/** One key per file version: two versions of a file, written at different times, are judged apart. */
const legacyFileKey = (file: LegacyFile): string =>
  JSON.stringify([file.chatId, file.artifactId, file.writtenAt]);

const legacyFileOfKey = (key: string): LegacyFile | undefined => {
  try {
    const value: unknown = JSON.parse(key);
    if (!Array.isArray(value) || value.length !== 3) return undefined;
    const [chatId, artifactId, writtenAt] = value as unknown[];
    return legacyFileOf({
      id: '',
      artifactId,
      conversationId: chatId,
      writtenAt,
    });
  } catch {
    return undefined;
  }
};

/**
 * The agents a row is kept to: its turn is built on the own work of each of them, so only people who can use every
 * one read the row, and nobody else learns it is there. Its own author or asker always reads it. An edition writes it on
 * the turn's rows; a row without it is judged as any other.
 */
export const agentUsersOnlyOf = (row: {
  agentUsersOnly?: unknown;
}): string[] =>
  Array.isArray(row.agentUsersOnly)
    ? [
        ...new Set(
          (row.agentUsersOnly as unknown[]).filter(
            (key): key is string => typeof key === 'string' && key !== '',
          ),
        ),
      ].sort()
    : [];

// ---- membership and consent ------------------------------------------------------------------------------

interface ShareRow {
  userId?: unknown;
  teamId?: unknown;
  addedAt?: unknown;
}

const shareRowsOf = (session: ReaderSession | undefined): ShareRow[] =>
  Array.isArray(session?.sharedWith)
    ? (session.sharedWith as unknown[]).filter(isPlain)
    : [];

const timeOf = (value: unknown): number | undefined => {
  if (value instanceof Date) return value.getTime();
  if (typeof value === 'string' || typeof value === 'number') {
    const at = new Date(value).getTime();
    return Number.isNaN(at) ? undefined : at;
  }
  return undefined;
};

/**
 * When `userId`'s current membership of the chat began, as a share with them records it: `owner`, or
 * `direct:<when their own share row was added>`. Undefined when they reach the chat only through a team or
 * the project, where no one row says when: a share with such a person is never trusted to cover them.
 */
export function memberSinceOf(
  session: ReaderSession,
  userId: string,
): string | undefined {
  if (idOf(session.userId) === userId) return 'owner';
  const own = shareRowsOf(session).find((r) => idOf(r.userId) === userId);
  if (!own) return undefined;
  const at = timeOf(own.addedAt);
  return `direct:${at === undefined ? '' : new Date(at).toISOString()}`;
}

/**
 * A share with someone in the chat through a team (or its project) alone, who has no row of their own to name
 * (`memberSinceOf` says none): it covers them while they read the chat that way, and no longer once they are added by
 * name (another membership). Shares since record which team rows they were in through (`teamMembershipOf`).
 */
export const TEAM_MEMBERSHIP = 'team';

/** The chat's team rows (only `teamIds`' when given), each as `<teamId>@<when it was added>`. */
export function teamWaysOf(
  session: ReaderSession | undefined,
  teamIds?: readonly string[],
): string[] {
  return shareRowsOf(session).flatMap((r) => {
    const team = idOf(r.teamId);
    if (team === undefined || (teamIds && !teamIds.includes(team))) return [];
    const at = timeOf(r.addedAt);
    return [`${team}@${at === undefined ? '' : new Date(at).toISOString()}`];
  });
}

/**
 * What a share with a member through `teamIds` alone records: `team:` and the rows of those teams then, so it ends once
 * none of those rows is left, and losing the chat and coming back another way (a team added again, another team)
 * starts a new membership. Bare `team` when no such row is found.
 */
export function teamMembershipOf(
  session: ReaderSession | undefined,
  teamIds: readonly string[],
): string {
  const ways = teamWaysOf(session, teamIds).sort();
  return ways.length > 0
    ? `${TEAM_MEMBERSHIP}:${ways.join(' ')}`
    : TEAM_MEMBERSHIP;
}

const sameMembership = (
  stored: unknown,
  current: string | undefined,
  ways: readonly string[] | undefined,
): boolean => {
  if (stored === TEAM_MEMBERSHIP) return current === undefined;
  if (typeof stored === 'string' && stored.startsWith(`${TEAM_MEMBERSHIP}:`))
    return (
      current === undefined &&
      ways !== undefined &&
      stored
        .slice(TEAM_MEMBERSHIP.length + 1)
        .split(' ')
        .some((way) => ways.includes(way))
    );
  if (current === undefined) return false;
  if (typeof stored === 'string' && stored === current) return true;
  // A share that recorded the membership's start as a time names the reader's own share row.
  const at = timeOf(stored);
  if (at === undefined || !current.startsWith('direct:')) return false;
  return timeOf(current.slice('direct:'.length)) === at;
};

interface ConsentRecord {
  ver?: unknown;
  at?: unknown;
  scope?: unknown;
  by?: unknown;
  /** The agents it stays with, and the earlier shares it counts on (`AnswerConsent`). */
  agents?: unknown;
  on?: unknown;
  /** A share with everyone: whom it was stopped for, one by one (`AnswerConsent.except`). */
  except?: unknown;
}

/** The consent recorded for `ver` of a row: on the row for its current version, else archived with that version. */
const consentAt = (row: ReaderRow, ver: string): ConsentRecord | undefined => {
  let consent: unknown;
  if (ver === versionOf(row)) {
    consent = row.consent;
  } else if (Array.isArray(row.labelHistory)) {
    const entry = (row.labelHistory as unknown[]).find(
      (e) => isPlain(e) && e.ver === ver,
    );
    consent = isPlain(entry) ? entry.consent : undefined;
  }
  if (!isPlain(consent) || consent.ver !== ver) return undefined;
  return consent;
};

/** Each version of a row that carries a share, with it, as `consentAt` reads them: its current one, and archived ones. */
const sharesOfRow = (
  row: Pick<ShareMarkRow, 'labelVer' | 'consent' | 'labelHistory'>,
): Array<{ ver: string; consent: ConsentRecord }> => {
  const out: Array<{ ver: string; consent: ConsentRecord }> = [];
  const current =
    typeof row.labelVer === 'string' && row.labelVer !== ''
      ? row.labelVer
      : LEGACY_LABEL_VER;
  if (isPlain(row.consent) && row.consent.ver === current)
    out.push({ ver: current, consent: row.consent });
  for (const entry of listOf<unknown>(row.labelHistory)) {
    if (
      isPlain(entry) &&
      typeof entry.ver === 'string' &&
      isPlain(entry.consent) &&
      entry.consent.ver === entry.ver
    )
      out.push({ ver: entry.ver, consent: entry.consent });
  }
  return out;
};

/** The agents a share stays with; undefined when what is stored can't be read as that, so it covers nobody. */
const agentsOfShare = (
  consent: ConsentRecord,
): readonly string[] | undefined => {
  const { agents } = consent;
  if (agents === undefined || agents === null) return [];
  return Array.isArray(agents) &&
    (agents as unknown[]).every((key) => typeof key === 'string' && key !== '')
    ? (agents as string[])
    : undefined;
};

/**
 * Whom a share with everyone, or a copy, was stopped for, one by one: none, or ids; undefined when what is stored can't
 * be read as that, so it covers nobody.
 */
const stoppedFor = (ids: unknown): readonly string[] | undefined => {
  if (ids === undefined || ids === null) return [];
  if (!Array.isArray(ids)) return undefined;
  const out = (ids as unknown[]).map(idOf);
  return out.every((id) => id !== undefined) ? out : undefined;
};

/** Whether what was stopped for someone leaves `viewer` out: them, or anyone at all for the one standing for every member. */
const leavesOut = (ids: unknown, viewer: Reader): boolean => {
  const stopped = stoppedFor(ids);
  return (
    stopped === undefined ||
    stopped.includes(viewer.userId) ||
    (viewer.everyMember === true && stopped.length > 0)
  );
};

/** The earlier rows, each at a version, that `on` of a share names; undefined when it can't be read as that. */
const countedOn = (on: unknown): readonly VersionRef[] | undefined => {
  if (on === undefined || on === null) return [];
  if (!Array.isArray(on)) return undefined;
  const refs: VersionRef[] = [];
  for (const entry of on as unknown[]) {
    const id = isPlain(entry) ? idOf(entry.row) : undefined;
    if (!isPlain(entry) || id === undefined || typeof entry.ver !== 'string')
      return undefined;
    refs.push({ id, ver: entry.ver });
  }
  return refs;
};

/** The earlier shares that the share of `ver` of `row` counts on: none when it has no share, or one no one can read. */
const sharesCountedOn = (row: ReaderRow, ver: string): readonly VersionRef[] =>
  countedOn(consentAt(row, ver)?.on) ?? [];

interface SharedCopy extends ReaderRow {
  messageType: typeof SHARED_ANSWER;
}

const isCopy = (row: ReaderRow | undefined): row is SharedCopy =>
  row?.messageType === SHARED_ANSWER;

/**
 * The answer a shared copy was made from, at the version copied: as the copy names it while it is there, else as it
 * kept it when it was taken out. The version is '' on a copy from before versions were kept; one taken out before its
 * answer was kept has none.
 */
const copiedFrom = (copy: ReaderRow): VersionRef | undefined => {
  const from = copy.removedAt == null ? copy.sharedFrom : copy.removedFrom;
  const id = isPlain(from) ? idOf(from.messageId) : undefined;
  if (!isPlain(from) || id === undefined) return undefined;
  return { id, ver: typeof from.ver === 'string' ? from.ver : '' };
};

/** The earlier shares a copy counts on, as a share in place does; undefined when they can't be read. */
const copyCountedOn = (copy: ReaderRow): readonly VersionRef[] | undefined =>
  countedOn(isPlain(copy.sharedFrom) ? copy.sharedFrom.on : undefined);

/** The agent thread whose answer a copy shows its room; none for a private answer's, whose thread holds no share. */
const threadOfCopy = (copy: ReaderRow): string | undefined =>
  isPlain(copy.sharedFrom) && copy.sharedFrom.fromAgentThread === true
    ? idOf(copy.sharedFrom.sessionId)
    : undefined;

/**
 * Whether `ver` of `row` was shared with `viewer`: shared with everyone in the chat but whom it was stopped for, or
 * with them by name while their membership is the one it was shared under, and they are a member now. A share with people covers only
 * the version current when it was made. A share is for the chat it was given in: read in `chats` (the chat read,
 * its room, its agent room), a row of any other chat (an answer a fork was built on) is shared with nobody here. A
 * row read with no chat id is one of the chat read.
 *
 * This is the one place that decides which chats a share covers: the reads, a turn's history and what a fork copies
 * all ask it, with the chats they read in (`Judge.chatsRead`). What else a share asks of a reader (the agents it stays
 * with, the shares it counts on) is `Judge.covered`, which every one of them asks, and `shareCovers` outside a read.
 */
export function consentCovers(
  row: ReaderRow,
  ver: string,
  viewer: Reader,
  chats?: ReadonlySet<string>,
): boolean {
  if (viewer.member !== true) return false;
  const where = idOf(row.sessionId);
  if (chats !== undefined && where !== undefined && !chats.has(where))
    return false;
  const consent = consentAt(row, ver);
  if (!consent) return false;
  const scope = consent.scope ?? 'everyone';
  if (scope === 'everyone') return !leavesOut(consent.except, viewer);
  if (scope !== 'people' || ver !== versionOf(row)) return false;
  const to = Array.isArray(row.consentTo) ? (row.consentTo as unknown[]) : [];
  return to.some(
    (entry) =>
      isPlain(entry) &&
      idOf(entry.userId) === viewer.userId &&
      sameMembership(entry.memberSince, viewer.memberSince, viewer.teamWays),
  );
}

/**
 * Whether `row`'s share of `ver` (its current version unless said) reaches a reader whose view of the chat starts at
 * `from` (`JoinCut`): one that covers them, made with everyone at or after `from`, or with people (it names them in
 * the membership that began then).
 */
export function sharedSince(
  row: ReaderRow,
  reader: Reader,
  from: number,
  ver: string = versionOf(row),
): boolean {
  const consent = consentAt(row, ver);
  if (!consent || !consentCovers(row, ver, reader)) return false;
  return (
    consent.scope === 'people' || (timeOf(consent.at) ?? -Infinity) >= from
  );
}

/** The reader as a member of `session`: their membership from their own share row, or as the caller says. */
const asMember = (
  reader: Reader,
  session: ReaderSession | undefined,
  member: boolean | undefined,
): Reader => {
  if (!session) return reader;
  const since = memberSinceOf(session, reader.userId);
  return {
    ...reader,
    member: reader.member ?? (since !== undefined || member === true),
    memberSince: reader.memberSince ?? since,
    teamWays: reader.teamWays ?? teamWaysOf(session),
  };
};

/** A share row from before the switch: an undated row counts as before. */
const sharedBefore = (row: ShareRow, switchAt: number): boolean => {
  const added = timeOf(row.addedAt);
  return added === undefined || added < switchAt;
};

/**
 * When the privacy rules started for the chat: the earlier of its own stamp and the time this build first served
 * (`switchAt`, as the boot stamp recorded it). A chat stamped first (a replica served it before the boot stamp ran)
 * started then; one that became a group chat only later is stamped later, after the rules had started for it.
 */
const switchOf = (
  session: ReaderSession,
  switchAt: number | undefined,
): number | undefined => {
  const stamped = timeOf(session.privacyStampedAt);
  if (stamped === undefined) return switchAt;
  return switchAt === undefined ? stamped : Math.min(stamped, switchAt);
};

/**
 * Visible to its project since before the switch: no build with the rules recorded it becoming so. Only such
 * a build records it, so a recorded time is never before the switch; compared with the switch times a build can read
 * (a stamp, the boot stamp's record), all written once it serves, a change made before them would pass as earlier.
 */
const projectVisibleBefore = (session: ReaderSession): boolean =>
  session.projectVisibility === 'project' &&
  (session.projectVisibleAt === undefined || session.projectVisibleAt === null);

/**
 * Whether the reader could already read the chat before the privacy rules started for it, so reads its answers from
 * before then as they always did: the owner; someone whose own share row is older than that (or carries no
 * date); with no row of their own, someone the chat reaches through a project it was visible to before then, or
 * through teams and whole-company rows all older than that. While nothing says when the rules started, every
 * member is.
 */
const readBeforeSwitch = (
  reader: Reader,
  session: ReaderSession | undefined,
  switchAt: number | undefined,
): boolean => {
  if (!session || reader.member !== true) return false;
  if (idOf(session.userId) === reader.userId) return true;
  const at = switchOf(session, switchAt);
  if (at === undefined) return true;
  const before = (r: ShareRow): boolean => sharedBefore(r, at);
  const rows = shareRowsOf(session);
  // Every member could read it then only when every way into it is older: each share row, and its project.
  if (reader.everyMember === true) {
    return (
      rows.every(before) &&
      (session.projectVisibility !== 'project' || projectVisibleBefore(session))
    );
  }
  const own = rows.find((r) => idOf(r.userId) === reader.userId);
  if (own) return before(own);
  if (projectVisibleBefore(session)) return true;
  const others = rows.filter((r) => idOf(r.userId) === undefined);
  return others.length > 0 && others.every(before);
};

/**
 * Whether a row with no label was written after its chat took on the privacy rules. A build with the rules labels
 * every answer it writes, so such a row comes from a build without them (an older replica during a deploy) and is
 * not an answer from before labels. Its write time, else the second its id was made in (a row of the stamp's own
 * second counts as after); a row whose time cannot be read is not taken to be from before.
 */
const unlabelledUnderRules = (
  row: ReaderRow,
  session: ReaderSession | undefined,
): boolean => {
  const stamped = timeOf(session?.privacyStampedAt);
  if (stamped === undefined) return false;
  const written = timeOf(row.createdAt);
  if (written !== undefined) return written >= stamped;
  const id = idOf(row._id);
  if (id === undefined || !/^[0-9a-f]{24}$/i.test(id)) return true;
  return parseInt(id.slice(0, 8), 16) >= Math.floor(stamped / 1000);
};

// ---- labels ----------------------------------------------------------------------------------------------

const isLabel = (value: unknown): value is AnswerProvenance => isPlain(value);

interface Version {
  /** The label of that version, when it has one. */
  label?: AnswerProvenance;
  state: LabelState;
  /**
   * The row's own steps and list keep it from a reader who did not ask (`labelMayLack`), whatever its label allows. The
   * label still says what it names. An archived version keeps which tools they called (`LabelHistoryEntry.steps`).
   */
  short?: true;
}

/** `state`, `label` of a row's current version, held against its own steps and list. */
const heldAgainstSteps = (
  row: ReaderRow,
  state: LabelState,
  label: AnswerProvenance | undefined,
): Version => ({
  state,
  ...(label && { label }),
  ...(label &&
    // One that names a person's own access is read by nobody else already, but by their share.
    listOf(label.direct.personal).length === 0 &&
    labelMayLack(row, label) && { short: true as const }),
});

/** A label read as a parent's: its version as linked, with no check of the stored text. */
const parentStateOf = (label: unknown, ver: string): LabelState => {
  if (!isPlain(label)) return 'unknown_version';
  const problems = labelProblems(label);
  if (problems.some((p) => p.startsWith(LABEL_UNKNOWN_VERSION))) {
    return 'unknown_version';
  }
  if (problems.length > 0) return 'incomplete';
  if (label.ver !== ver) return 'stale';
  const reasons = label.incomplete;
  if (
    label.complete !== true ||
    (Array.isArray(reasons) && reasons.length > 0)
  ) {
    return 'incomplete';
  }
  return 'ok';
};

/** `ver` of a row: its current label (with the stored-text check) or an archived one. */
const versionAt = (row: ReaderRow, ver: string, own: boolean): Version => {
  if (own) {
    const state = labelStateOf(row);
    return heldAgainstSteps(
      row,
      state,
      state === 'ok' ? (row.provenance as AnswerProvenance) : undefined,
    );
  }
  const current = versionOf(row);
  if (ver === LEGACY_LABEL_VER) {
    const archived =
      Array.isArray(row.labelHistory) &&
      (row.labelHistory as unknown[]).some(
        (e) => isPlain(e) && e.ver === LEGACY_LABEL_VER,
      );
    return {
      state: current === LEGACY_LABEL_VER || archived ? 'legacy' : 'missing',
    };
  }
  let label: unknown;
  // An entry that kept no steps: none of them is known.
  let then: ReaderRow = { sourcesRead: {} };
  if (ver === current) {
    label = row.provenance;
  } else if (Array.isArray(row.labelHistory)) {
    const entry = (row.labelHistory as unknown[]).find(
      (e) => isPlain(e) && e.ver === ver,
    );
    label = isPlain(entry) ? entry.provenance : undefined;
    if (isPlain(entry) && Array.isArray(entry.steps))
      then = { parts: entry.steps, sourcesRead: entry.sourcesRead };
  }
  if (label === undefined || label === null) return { state: 'missing' };
  const state = parentStateOf(label, ver);
  const read = state === 'ok' && isLabel(label) ? label : undefined;
  return heldAgainstSteps(ver === current ? row : then, state, read);
};

const HIDDEN_BY_STATE: Record<Exclude<LabelState, 'ok'>, HiddenReason> = {
  legacy: 'label_missing',
  missing: 'label_missing',
  unknown_version: 'label_unknown_version',
  stale: 'label_stale',
  incomplete: 'label_incomplete',
};

const listOf = <T>(value: unknown): T[] =>
  Array.isArray(value) ? (value as T[]) : [];

/** An asker's part of a fold as the direct sources of a label of theirs, to judge as one (`Judge.direct`). */
const asLabel = (part: AskerPart): AnswerProvenance =>
  ({
    direct: {
      records: [...part.ids],
      projects: [...part.projects],
      personal: [...part.personal],
      agents: [...part.agents].map((key) => ({ key })),
      chat: [...part.uploads].map((conversationId) => ({ conversationId })),
    },
  }) as unknown as AnswerProvenance;

// ---- the judge -------------------------------------------------------------------------------------------

/** A settled outcome, or the reason it hides. */
type Outcome = 'pass' | 'unchecked' | HiddenReason;

/** Which reason a row hides for when several apply: the first settled denial, else unchecked. */
const PRIORITY: readonly HiddenReason[] = [
  'personal',
  'agent',
  'sources',
  'deleted',
  'parent',
  'label_unknown_version',
  'label_stale',
  'label_incomplete',
  'label_missing',
];

const combine = (outcomes: readonly Outcome[]): Outcome => {
  for (const reason of PRIORITY) if (outcomes.includes(reason)) return reason;
  if (outcomes.includes('unchecked') || outcomes.includes('check_failed')) {
    return 'unchecked';
  }
  return 'pass';
};

interface JudgeOptions {
  /** When the privacy rules started (`VisibilityDeps.switchAt`); read before judging any row from before labels. */
  switchAt?: number;
  /** Where the access request goes, when no wiring at start said. */
  appConfig?: AppConfig;
  /** Agents the caller already knows the reader may use. */
  usableAgents?: readonly string[];
  session?: ReaderSession;
  /** Whose rows with no author or asker stored are: the chat's owner when they were written. */
  ownerId?: string;
  timeoutMs?: number;
  known?: Readable;
  extraIds?: readonly string[];
  labelsLoaded?: boolean;
  /** Rows this judge may read to make closures; `CLOSURE_ROWS_MAX` unless said. */
  closureRowsMax?: number;
  /** Rows the walk of every version behind the rows (`prepareTree`) may read, at any depth; else 32 levels or 2,000 rows. */
  treeRowsMax?: number;
  /** The chats the read happens in, when not the session's (`VisibleRowsOptions.chatsRead`). */
  chatsRead?: readonly string[];
  /** The share check's walk: the agents of the chat and the row, asked about beside those the labels name. */
  sharing?: readonly string[];
  /**
   * Judged for what the reader's own model is given, never for display: a source deleted since, or a record whose
   * check could not settle (the access service failed or ran out of time), counts against the asker too, as one they
   * lost; and an earlier answer of their own hides a later one for what it lost (`asParent`), so the later one is lost
   * to their model as it is.
   */
  forModel?: boolean;
  /** Another person's answer passes to the per-record view, whatever its label says (`strictLabels`). */
  perRecordOthers?: boolean;
}

/**
 * One reader's judgement of a set of rows: the rows and the closures of the versions to judge are read first (a
 * closure holds everything the earlier versions behind a version name), then every id is asked in one request, then
 * each row is judged from what was read. The share check instead walks every earlier version (`prepareTree`).
 */
class Judge {
  readonly rows = new Map<string, ReaderRow>();
  private readonly memo = new Map<string, Outcome>();
  private readonly inProgress = new Set<string>();
  private readable: ReadableAnswer;
  private readonly agentUse = new Map<string, boolean | undefined>();
  private readonly chats = new Map<string, boolean | undefined>();
  private readonly projects = new Map<string, ProjectRead>();
  /** Rows whose earlier versions were not all read (too deep or too many): they hide. */
  private readonly cut = new Set<string>();
  /** For each run a file parent names, the row versions it wrote in the chats read; empty when none was found. */
  private readonly writers = new Map<
    string,
    Array<{ id: string; ver: string }>
  >();
  private readonly sessionIds: Set<string>;
  private readonly sharesRead: ReadonlySet<string> | undefined;
  /**
   * The chats whose uploads a member reads without a check of that chat: those this read happens in. A fork deciding
   * what to copy names the fork (`chatsRead`), so an upload of the room is checked there as the fork's own reads check it.
   */
  private readonly uploadChats: ReadonlySet<string>;
  /** Answers from before labels named as `text` parents of someone else's asking, by id: how each fares for the reader. */
  private readonly legacyText = new Map<string, Outcome>();
  /** Files written before the rules, named with no run, by `legacyFileKey`: how each fares for the reader. */
  private readonly legacyFiles = new Map<string, Outcome>();
  /** The shares that ask more of a reader than their consent, by `id@ver`: whether each covers the reader (`covered`). */
  private readonly coverMemo = new Map<string, boolean>();
  /** The threads copies were made in, by id, read for `readsThreadOf`: null for one that is gone, none when not read. */
  private readonly threads = new Map<string, ReaderSession | null>();
  /** Judged by closures (`prepare`), or by the walk of every earlier version (`prepareTree`, or a closure missing). */
  private byClosure = false;
  /** Each version's closure this read uses or made, by `id@ver`. */
  private readonly closures = new Map<string, Closure>();
  /** The rows given to judge: the chats the writers of their files are looked for in. */
  private given: readonly ReaderRow[] = [];

  constructor(
    readonly reader: Reader,
    private readonly deps: VisibilityDeps,
    private readonly opts: JudgeOptions,
  ) {
    this.readable = failedAnswer(deps.now());
    const s = opts.session;
    this.sessionIds = new Set(
      [idOf(s?._id), idOf(s?.parentId), idOf(s?.agentRoomId)].filter(
        (id): id is string => id !== undefined,
      ),
    );
    this.sharesRead =
      opts.chatsRead !== undefined
        ? new Set(opts.chatsRead)
        : idOf(s?._id) === undefined
          ? undefined
          : this.sessionIds;
    this.uploadChats =
      opts.chatsRead !== undefined ? new Set(opts.chatsRead) : this.sessionIds;
  }

  get validUntil(): number {
    return Math.min(this.readable.validUntil, this.deps.now() + VERDICT_TTL_MS);
  }

  get checkFailed(): boolean {
    return this.readable.failed;
  }

  /**
   * The chats this read happens in, for `consentCovers`: those the caller names, else the session's own (the chat
   * read, its room, its agent room). None named (a read of several chats) leaves every share as it is.
   */
  get chatsRead(): ReadonlySet<string> | undefined {
    return this.sharesRead;
  }

  private ownerOfSession(row: ReaderRow): string | undefined {
    const s = this.opts.session;
    if (!s) return undefined;
    const rowSession = idOf(row.sessionId);
    const sessionId = idOf(s._id);
    // A row read without its chat id is one of the chat being read; a chat given without an id stands for every
    // chat of the rows (all of one owner's, as a search of their own chats reads them).
    if (
      rowSession !== undefined &&
      sessionId !== undefined &&
      rowSession !== sessionId
    ) {
      return undefined;
    }
    return this.opts.ownerId ?? idOf(s.userId);
  }

  askerOf(row: ReaderRow): string | undefined {
    return (
      idOf(row.requestedBy) ?? idOf(row.senderId) ?? this.ownerOfSession(row)
    );
  }

  /**
   * Reads `rows` (and their label fields when they do not carry them), the closure of each version to judge (their
   * own, and any of `versions`), and every id. A closure that cannot be had leaves the whole read to the walk.
   */
  async prepare(
    rows: readonly ReaderRow[],
    versions: readonly VersionRef[] = [],
  ): Promise<void> {
    await this.loadRows(rows);
    const folds = await this.loadClosures(rows, versions);
    if (folds) {
      this.byClosure = true;
      await this.settle([], folds);
      return;
    }
    await this.settle(await this.walkFrom(rows));
  }

  /** Reads `rows`, every version behind them a level at a time, and every id: what the share check walks. */
  async prepareTree(rows: readonly ReaderRow[]): Promise<void> {
    await this.settle(await this.loadTree(rows));
  }

  /** Reads `rows` with their label fields and every version behind them; returns the labels read. */
  async loadTree(rows: readonly ReaderRow[]): Promise<AnswerProvenance[]> {
    await this.loadRows(rows);
    return this.walkFrom(rows);
  }

  /** The rows to judge, with their stored label fields. */
  private async loadRows(rows: readonly ReaderRow[]): Promise<void> {
    this.given = rows;
    const orgId = this.reader.orgId;
    const toLoad: string[] = [];
    for (const row of rows) {
      const id = idOf(row._id);
      if (id === undefined) continue;
      this.rows.set(id, row);
      if (isLabelledType(row) && this.opts.labelsLoaded !== true)
        toLoad.push(id);
    }
    if (toLoad.length > 0) {
      const loaded = await this.load(orgId, toLoad);
      for (const id of toLoad) {
        const stored = loaded.get(id);
        const given = this.rows.get(id) as ReaderRow;
        // The label, and the text it is checked against, are the stored ones, never what a caller passes in: a
        // read may have reshaped the row it shows.
        this.rows.set(
          id,
          stored
            ? {
                ...given,
                content: stored.content,
                parts: stored.parts,
                labelVer: stored.labelVer,
                provenance: stored.provenance,
                labelHistory: stored.labelHistory,
                sourcesRead: stored.sourcesRead,
                threadText: stored.threadText,
                consent: stored.consent,
                consentTo: stored.consentTo,
                ...(stored.requestedBy !== undefined && {
                  requestedBy: stored.requestedBy,
                }),
                ...(stored.senderId !== undefined && {
                  senderId: stored.senderId,
                }),
                ...(stored.respondingAgentKey !== undefined && {
                  respondingAgentKey: stored.respondingAgentKey,
                }),
                ...(stored.agentUsersOnly !== undefined && {
                  agentUsersOnly: stored.agentUsersOnly,
                }),
                // A page's row may name no chat; what is kept of the row (its closure) is looked up by it.
                ...(given.sessionId === undefined &&
                  stored.sessionId !== undefined && {
                    sessionId: stored.sessionId,
                  }),
              }
            : {
                ...given,
                provenance: undefined,
                labelHistory: undefined,
                threadText: 'unread',
              },
        );
      }
    }
  }

  /** Every earlier version `rows` (read with `loadRows`) were given, a level at a time; returns the labels read. */
  private async walkFrom(
    rows: readonly ReaderRow[],
  ): Promise<AnswerProvenance[]> {
    const orgId = this.reader.orgId;
    const rowsMax = this.opts.treeRowsMax ?? MAX_JUDGED_ROWS;
    const depthMax = this.opts.treeRowsMax ?? MAX_PARENT_DEPTH;
    let frontier: Array<{ id: string; ver: string; own: boolean }> = [];
    for (const row of rows) {
      const id = idOf(row._id);
      if (id !== undefined && (isLabelledType(row) || isCopy(row))) {
        frontier.push({
          id,
          ver: versionOf(this.rows.get(id) as ReaderRow),
          own: true,
        });
      }
    }
    const labels: AnswerProvenance[] = [];
    const seen = new Set<string>();
    for (let depth = 0; frontier.length > 0; depth += 1) {
      const next: Array<{ id: string; ver: string; own: boolean }> = [];
      const unread: string[] = [];
      const runs = new Set<string>();
      for (const { id, ver, own } of frontier) {
        const key = `${id}@${ver}`;
        if (seen.has(key)) continue;
        seen.add(key);
        const row = this.rows.get(id);
        if (!row) continue;
        // What its share counts on (`covered`), or a copy is judged by (`copyOutcome`): one not read covers nobody.
        if (depth + 1 < depthMax && this.rows.size < rowsMax) {
          const named = isCopy(row)
            ? this.behindCopy(row)
            : sharesCountedOn(row, ver);
          for (const ref of named) {
            next.push({ ...ref, own: false });
            if (!this.rows.has(ref.id)) unread.push(ref.id);
          }
        }
        if (isCopy(row)) continue;
        const { label } = versionAt(row, ver, own);
        if (!label) continue;
        labels.push(label);
        for (const parent of listOf<LabelParent>(label.parents)) {
          if (!isPlain(parent) || typeof parent.id !== 'string') continue;
          if (parent.id === '') {
            // A file the run read: read below by the run that wrote it, at the version that run wrote.
            const runId = writingRunOf(parent);
            if (runId === undefined || this.writers.has(runId)) continue;
            if (depth + 1 >= depthMax || this.rows.size >= rowsMax) {
              this.cut.add(`${id}@${ver}`);
              continue;
            }
            runs.add(runId);
            continue;
          }
          if (depth + 1 >= depthMax || this.rows.size >= rowsMax) {
            this.cut.add(`${id}@${ver}`);
            continue;
          }
          next.push({ id: parent.id, ver: parent.ver, own: false });
          if (!this.rows.has(parent.id)) unread.push(parent.id);
        }
      }
      if (unread.length > 0) {
        const loaded = await this.load(orgId, [...new Set(unread)]);
        for (const [id, row] of loaded) this.rows.set(id, row);
      }
      if (runs.size > 0) {
        next.push(...(await this.loadWriters(orgId, [...runs], rows)));
      }
      frontier = next;
    }
    return labels;
  }

  /**
   * The row version each run wrote, read by run from the chats being read (this chat, its room, the rows' own chats).
   * A run found in none of them, or a read that fails, leaves its file parent unresolved: it hides.
   */
  private async loadWriters(
    orgId: string,
    runIds: readonly string[],
    given: readonly ReaderRow[],
  ): Promise<Array<{ id: string; ver: string; own: boolean }>> {
    for (const runId of runIds) this.writers.set(runId, []);
    const sessions = new Set(this.sessionIds);
    for (const row of given) {
      const sessionId = idOf(row.sessionId);
      if (sessionId !== undefined) sessions.add(sessionId);
    }
    if (sessions.size === 0) return [];
    let found: readonly ReaderRow[];
    try {
      found = await this.deps.runs(orgId, [...sessions], runIds);
    } catch {
      return [];
    }
    const asked = new Set(runIds);
    const out: Array<{ id: string; ver: string; own: boolean }> = [];
    for (const row of found) {
      const id = idOf(row._id);
      if (
        id === undefined ||
        !isLabelledType(row) ||
        !sessions.has(idOf(row.sessionId) ?? '')
      )
        continue;
      // Each version of the row a run asked for wrote: the current one, or one archived on a regenerate or an edit.
      const wrote: Array<{ runId: string; ver: string }> = [];
      const runId = runOf(row);
      if (runId !== undefined && asked.has(runId)) {
        wrote.push({ runId, ver: versionOf(row) });
      }
      for (const entry of listOf<unknown>(row.labelHistory)) {
        if (
          isPlain(entry) &&
          typeof entry.runId === 'string' &&
          asked.has(entry.runId) &&
          typeof entry.ver === 'string' &&
          entry.ver !== ''
        ) {
          wrote.push({ runId: entry.runId, ver: entry.ver });
        }
      }
      if (wrote.length === 0) continue;
      if (!this.rows.has(id)) this.rows.set(id, row);
      for (const { runId, ver } of wrote) {
        this.writers.get(runId)?.push({ id, ver });
        out.push({ id, ver, own: false });
      }
    }
    return out;
  }

  /**
   * Whether `ver` of `row` restricts nobody: a complete label naming no record, container, person,
   * agent, upload or project, with no mark this build can vouch for, built only on versions that restrict nobody
   * either. A row shared on consent never does, nor one whose versions were not all read.
   */
  pubAt(
    row: ReaderRow,
    ver: string,
    own: boolean,
    memo = new Map<string, boolean>(),
  ): boolean {
    if (this.byClosure) return this.pubByClosure(row, ver, own);
    const key = `${idOf(row._id) ?? ''}@${ver}`;
    const known = memo.get(key);
    if (known !== undefined) return known;
    // Until it is decided, a version met again on its own walk is a loop: not public.
    memo.set(key, false);
    const pub = this.pubOnce(row, ver, own, key, memo);
    memo.set(key, pub);
    return pub;
  }

  private pubOnce(
    row: ReaderRow,
    ver: string,
    own: boolean,
    key: string,
    memo: Map<string, boolean>,
  ): boolean {
    if (this.cut.has(key) || row.consent != null) return false;
    const { state, label, short } = versionAt(row, ver, own);
    if (state !== 'ok' || short || !label?.complete) return false;
    if (listOf(label.incomplete).length > 0) return false;
    const direct: Plain = isPlain(label.direct) ? label.direct : {};
    // Marks too: no store says which attestations still hold, so none is taken as valid.
    if (Object.values(direct).some((ids) => listOf(ids).length > 0)) {
      return false;
    }
    const parents = listOf<unknown>(label.parents);
    // Built on no other row, the label's own word counts too: its writer saw the run, this check sees the label.
    if (parents.length === 0 && !label.pub) return false;
    return parents.every((parent) => {
      if (!isPlain(parent) || typeof parent.id !== 'string') return false;
      // What reached the run through someone else's share, or an artifact, was never the sender's to send.
      if (parent.mode === 'grant' || parent.mode === 'preswitch') return false;
      if (typeof parent.artifactId === 'string' && parent.artifactId !== '')
        return false;
      const stored = this.rows.get(parent.id);
      return (
        stored !== undefined &&
        typeof parent.ver === 'string' &&
        this.pubAt(stored, parent.ver, false, memo)
      );
    });
  }

  private async load(
    orgId: string,
    ids: readonly string[],
  ): Promise<ReadonlyMap<string, ReaderRow>> {
    try {
      return await this.deps.labels(orgId, ids);
    } catch {
      // Unread labels are missing labels: every row read this way is its asker's alone.
      return new Map();
    }
  }

  /**
   * One access request for every id the labels and closures name, and the agent, chat and project checks they need.
   */
  private async settle(
    labels: readonly AnswerProvenance[],
    folds: readonly Fold[] = [],
  ): Promise<void> {
    const ids = new Set<string>(this.opts.extraIds ?? []);
    const agents = new Set<string>();
    const chats = new Set<string>();
    const projects = new Set<string>();
    const legacy = new Set<string>();
    // An agent's thread that a copy was made in is read by its room's people who can use its agent.
    for (const thread of await this.threadsOfCopies()) {
      const agent = idOf(thread.agentKey);
      const room = idOf(thread.agentRoomId);
      if (room === undefined) continue;
      if (agent !== undefined) agents.add(agent);
      if (!this.uploadChats.has(room)) chats.add(room);
    }
    // The agents that the shares of the rows read stay with, when a share would cover the reader (`covered`); a share's
    // own check asks about the agents that answered too.
    for (const key of this.opts.sharing ?? []) agents.add(key);
    for (const row of this.rows.values()) {
      const responder = idOf(row.respondingAgentKey);
      if (this.opts.sharing !== undefined && responder !== undefined)
        agents.add(responder);
      for (const { ver, consent } of sharesOfRow(row)) {
        const stays = agentsOfShare(consent) ?? [];
        if (
          stays.length > 0 &&
          consentCovers(row, ver, this.reader, this.chatsRead)
        )
          for (const key of stays) agents.add(key);
      }
    }
    for (const fold of folds) {
      for (const part of fold.askers.values()) {
        for (const id of part.ids) ids.add(id);
        for (const pid of part.projects) projects.add(pid);
      }
      for (const key of fold.agents) agents.add(key);
      for (const cid of fold.uploads)
        if (cid !== '' && !this.uploadChats.has(cid)) chats.add(cid);
      for (const id of fold.legacy) legacy.add(id);
    }
    for (const label of labels) {
      for (const parent of listOf<LabelParent>(label.parents)) {
        if (!isPlain(parent) || parent.mode !== 'text') continue;
        if (parent.ver === LEGACY_LABEL_VER && typeof parent.id === 'string')
          legacy.add(parent.id);
      }
      const direct: Plain = isPlain(label.direct) ? label.direct : {};
      for (const id of listOf<string>(direct.records))
        if (typeof id === 'string') ids.add(id);
      for (const id of listOf<string>(direct.nodes))
        if (typeof id === 'string') ids.add(id);
      for (const a of listOf<unknown>(direct.agents))
        if (isPlain(a) && typeof a.key === 'string') agents.add(a.key);
      for (const c of listOf<unknown>(direct.chat)) {
        const cid =
          isPlain(c) && typeof c.conversationId === 'string'
            ? c.conversationId
            : '';
        if (cid !== '' && !this.uploadChats.has(cid)) chats.add(cid);
      }
      for (const p of listOf<string>(direct.projects))
        if (typeof p === 'string') projects.add(p);
    }
    const timeoutMs = this.opts.timeoutMs ?? DEFAULT_CHECK_TIMEOUT_MS;
    const quietly = <T>(work: Promise<T>): Promise<T | undefined> =>
      work.catch(() => undefined);
    const [readable] = await Promise.all([
      this.readAll([...ids], timeoutMs),
      this.settleLegacyText(legacy, timeoutMs),
      this.settleLegacyFiles(labels, folds),
      ...[...agents].map(async (key) =>
        this.opts.usableAgents?.includes(key) === true
          ? this.agentUse.set(key, true)
          : this.agentUse.set(
              key,
              await quietly(
                this.deps.canUseAgent(
                  this.reader,
                  key,
                  this.sessionIds.size > 0 ? this.sessionIds : undefined,
                ),
              ),
            ),
      ),
      ...[...chats].map(async (cid) =>
        this.chats.set(
          cid,
          await quietly(this.deps.canReadConversation(this.reader, cid)),
        ),
      ),
      ...[...projects].map(async (pid) =>
        this.projects.set(
          pid,
          await quietly(this.deps.canReadProject(this.reader, pid)),
        ),
      ),
    ]);
    this.readable = readable;
  }

  /** The threads whose answers the copies this read holds were made from: those an original was read for (`behindCopy`). */
  private async threadsOfCopies(): Promise<ReaderSession[]> {
    const ids = new Set<string>();
    for (const row of this.rows.values()) {
      const original = isCopy(row) ? copiedFrom(row) : undefined;
      const id = original && idOf(this.rows.get(original.id)?.sessionId);
      if (id !== undefined && !this.uploadChats.has(id)) ids.add(id);
    }
    const unread = [...ids].filter((id) => !this.threads.has(id));
    if (unread.length > 0) {
      const chats = await this.deps
        .chats(this.reader.orgId, unread)
        .catch(() => undefined);
      if (chats)
        for (const id of unread) this.threads.set(id, chats.get(id) ?? null);
    }
    return [...this.threads.values()].filter((thread) => thread !== null);
  }

  /**
   * The answers from before labels that the labels and closures read here name as `text` parents (`parentIds`) of
   * someone else's asking. One passes for a reader who could read its chat before the rules started,
   * when the per-record view of its turn still shows it to them, exactly as their own read of it would. Their chats
   * and turns are read once per chat, and their records asked within the read's own deadline. What cannot be read
   * leaves the parent unchecked; a row written under the rules, a reader added since, or a turn the view withholds
   * hides it.
   */
  private async settleLegacyText(
    parentIds: Iterable<string>,
    timeoutMs: number,
  ): Promise<void> {
    const wanted = new Map<string, ReaderRow>();
    for (const id of parentIds) {
      const row = this.rows.get(id);
      // Its asker reads it as ever. A row labelled since holds another version's text and sources, so the
      // version given cannot be checked: it is judged as before, for its asker alone.
      if (
        !row ||
        !isLabelledType(row) ||
        versionOf(row) !== LEGACY_LABEL_VER ||
        this.askerOf(row) === this.reader.userId
      )
        continue;
      if (row.threadText !== undefined) {
        this.legacyText.set(id, 'parent');
        continue;
      }
      wanted.set(id, row);
    }
    if (wanted.size === 0) return;
    const orgId = this.reader.orgId;
    const readId = idOf(this.opts.session?._id);
    // The turns are read within the read's one deadline: a turn the store has not given by then is not read.
    const deadline = this.opts.known?.deadline ?? Date.now() + timeoutMs;
    const bySession = new Map<
      string,
      Array<{ id: string; row: ReaderRow; seq: number }>
    >();
    for (const [id, row] of wanted) {
      const sessionId = idOf(row.sessionId) ?? readId;
      if (sessionId === undefined || typeof row.seq !== 'number') {
        this.legacyText.set(id, 'parent');
        continue;
      }
      const list = bySession.get(sessionId) ?? [];
      list.push({ id, row, seq: row.seq });
      bySession.set(sessionId, list);
    }
    const others = [...bySession.keys()].filter((id) => id !== readId);
    const [chats, switchAt] = await Promise.all([
      others.length > 0
        ? this.deps.chats(orgId, others).catch(() => undefined)
        : Promise.resolve(new Map<string, ReaderSession>()),
      // A failed read of when the rules started leaves only the owner and undated share rows as earlier readers.
      this.deps.switchAt(orgId).catch(() => 0),
    ]);
    await Promise.all(
      [...bySession].map(async ([sessionId, parents]) => {
        const same = sessionId === readId;
        const chat = same ? this.opts.session : chats?.get(sessionId);
        if (!chat) {
          for (const p of parents)
            this.legacyText.set(p.id, chats ? 'parent' : 'unchecked');
          return;
        }
        const seen = parents.filter((p) => {
          const before =
            !unlabelledUnderRules(p.row, chat) &&
            this.couldReadBefore(chat, same, switchAt);
          if (!before) this.legacyText.set(p.id, 'parent');
          return before;
        });
        if (seen.length === 0) return;
        const top = Math.max(...seen.map((p) => p.seq));
        const bottom = Math.min(...seen.map((p) => p.seq));
        const limit = Math.min(
          top - bottom + 1 + LEGACY_TURN_LEAD,
          LEGACY_ROWS_MAX,
        );
        try {
          const rows = [
            ...(await beforeDeadline(
              deadline,
              this.deps.rowsUpTo(orgId, sessionId, top, limit),
            )),
          ].reverse();
          const shown = await this.deps.perRecordView(
            this.reader,
            rows,
            idOf(chat.userId),
            {
              known: this.opts.known,
              timeoutMs,
              // The read may begin inside a turn whose question it left out: that turn cannot be judged.
              leadUnknown: rows.length >= limit,
              appConfig: this.opts.appConfig,
              agentKey: idOf(chat.agentKey),
            },
          );
          const byId = new Map(shown.map((m) => [idOf(m._id), m]));
          for (const p of seen) {
            const view = byId.get(p.id) as Plain | undefined;
            const hidden = view?.answerHidden;
            this.legacyText.set(
              p.id,
              view === undefined
                ? 'unchecked'
                : !isPlain(hidden)
                  ? 'pass'
                  : hidden.reason === ANSWER_UNCONFIRMED.reason
                    ? 'unchecked'
                    : 'parent',
            );
          }
        } catch {
          for (const p of seen) this.legacyText.set(p.id, 'unchecked');
        }
      }),
    );
  }

  /**
   * The files the labels read here name with no run, whose record says which chat they belong to and when they were
   * last written: one written before the rules started for its chat is judged as an
   * answer from then, and passes for a reader who could read that chat before them. A file named with no run and
   * without both is its asker's alone. The rows judged count too: judged by closures, a read walks no label, and a
   * row's own files are judged at every read (`fileParent`).
   */
  private async settleLegacyFiles(
    labels: readonly AnswerProvenance[],
    folds: readonly Fold[] = [],
  ): Promise<void> {
    const wanted = new Map<string, LegacyFile>();
    const judged = this.given.flatMap((given) => {
      const id = idOf(given._id);
      const row = id === undefined ? undefined : this.rows.get(id);
      const label = row ? this.parentLabelOf(row, versionOf(row)) : undefined;
      return label ? [label] : [];
    });
    for (const label of [...labels, ...judged]) {
      for (const parent of listOf<LabelParent>(label.parents)) {
        const file = legacyFileOf(parent);
        if (file) wanted.set(legacyFileKey(file), file);
      }
    }
    for (const fold of folds) {
      for (const key of fold.legacyFiles) {
        const file = legacyFileOfKey(key);
        if (file) wanted.set(key, file);
      }
    }
    if (wanted.size === 0) return;
    const orgId = this.reader.orgId;
    const readId = idOf(this.opts.session?._id);
    const others = [
      ...new Set([...wanted.values()].map((w) => w.chatId)),
    ].filter((id) => id !== readId);
    const [chats, switchAt] = await Promise.all([
      others.length > 0
        ? this.deps.chats(orgId, others).catch(() => undefined)
        : Promise.resolve(new Map<string, ReaderSession>()),
      // A failed read of when the rules started leaves only the owner and undated share rows as earlier readers.
      this.deps.switchAt(orgId).catch(() => 0),
    ]);
    for (const [key, { chatId, writtenAt }] of wanted) {
      const same = chatId === readId;
      const chat = same ? this.opts.session : chats?.get(chatId);
      if (!chat) {
        this.legacyFiles.set(key, chats ? 'parent' : 'unchecked');
        continue;
      }
      const at = switchOf(chat, switchAt);
      const before = at === undefined || writtenAt < at;
      this.legacyFiles.set(
        key,
        before && this.couldReadBefore(chat, same, switchAt)
          ? 'pass'
          : 'parent',
      );
    }
  }

  /**
   * Whether the reader could read `chat` before the rules started for it. The chat being read answers by its members.
   * Another chat (a private thread's room) answers only by what its own rows say: its owner, or a share row of the
   * reader's own.
   */
  private couldReadBefore(
    chat: ReaderSession,
    same: boolean,
    switchAt: number | undefined,
  ): boolean {
    if (same) return readBeforeSwitch(this.reader, chat, switchAt);
    const userId = this.reader.userId;
    if (idOf(chat.userId) === userId) return true;
    const own = shareRowsOf(chat).find((r) => idOf(r.userId) === userId);
    const at = switchOf(chat, switchAt);
    return own !== undefined && (at === undefined || sharedBefore(own, at));
  }

  private async readAll(
    ids: string[],
    timeoutMs: number,
  ): Promise<ReadableAnswer> {
    const now = this.deps.now();
    if (ids.length === 0) {
      return {
        readable: new Set(),
        asked: new Set(),
        deleted: new Set(),
        failed: false,
        validUntil: now + VERDICT_TTL_MS,
      };
    }
    const readable = new Set<string>();
    const asked = new Set<string>();
    const deleted = new Set<string>();
    const published = new Set<string>();
    const publishedUnread = new Set<string>();
    let failed = false;
    let validUntil = now + VERDICT_TTL_MS;
    for (let i = 0; i < ids.length; i += READ_IDS_MAX) {
      const chunk = ids.slice(i, i + READ_IDS_MAX);
      let answer: ReadableAnswer;
      try {
        answer = await this.deps.readable(
          this.reader,
          chunk,
          timeoutMs,
          this.opts.known,
          this.opts.appConfig,
        );
      } catch {
        answer = failedAnswer(now);
      }
      for (const id of answer.readable) readable.add(id);
      for (const id of answer.asked) asked.add(id);
      for (const id of answer.deleted) deleted.add(id);
      for (const id of answer.published ?? []) published.add(id);
      for (const id of answer.publishedUnread ?? []) publishedUnread.add(id);
      failed = failed || answer.failed;
      validUntil = Math.min(validUntil, answer.validUntil);
    }
    return {
      readable,
      asked,
      deleted,
      published,
      publishedUnread,
      failed,
      validUntil,
    };
  }

  /** How `ver` of `row` fares for the reader; `own` judges its current text, else it is a version a later row was given. */
  judge(row: ReaderRow, ver: string, own: boolean): Outcome {
    const id = idOf(row._id) ?? '';
    const key = `${id}@${ver}:${own ? 'own' : 'parent'}`;
    const memo = this.memo.get(key);
    if (memo !== undefined) return memo;
    if (this.inProgress.has(key)) return 'parent';
    this.inProgress.add(key);
    const outcome = this.judgeVersion(row, ver, own);
    this.inProgress.delete(key);
    this.memo.set(key, outcome);
    return outcome;
  }

  /**
   * Whether the share of `ver` of `row` covers the reader now: it was shared with them here (`consentCovers`), they can
   * use every agent it stays with, and every earlier share it counts on holds for them. What cannot be settled, or
   * read, covers nobody. A share that a message of an agent thread's answer counts on is also here in that `thread`:
   * shared with everyone there, it is shared with everyone in the room.
   */
  covered(row: ReaderRow, ver: string, thread?: string): boolean {
    const chats =
      thread === undefined || this.chatsRead === undefined
        ? this.chatsRead
        : new Set([...this.chatsRead, thread]);
    if (!consentCovers(row, ver, this.reader, chats)) return false;
    const consent = consentAt(row, ver);
    const agents = consent && agentsOfShare(consent);
    const on = consent && countedOn(consent.on);
    if (!agents || !on) return false;
    if (agents.some((key) => this.agentUse.get(key) !== true)) return false;
    if (on.length === 0) return true;
    const key = `${idOf(row._id) ?? ''}@${ver}|${thread ?? ''}`;
    const known = this.coverMemo.get(key);
    if (known !== undefined) return known;
    // Until it is decided, a share met again on its own way counts on itself: it covers nobody.
    this.coverMemo.set(key, false);
    const covers = on.every((ref) => this.holds(ref, thread));
    this.coverMemo.set(key, covers);
    return covers;
  }

  /** The row versions that wrote the files of a run named by a parent this read found; none when it found none. */
  wroteFilesOf(runId: string): ReadonlyArray<{ id: string; ver: string }> {
    return this.writers.get(runId) ?? [];
  }

  /** Whether the reader can use an agent this read asked about; what it could not say is no. */
  mayUse(agentKey: string): boolean {
    return this.agentUse.get(agentKey) === true;
  }

  /**
   * Whether an earlier share that another one counts on holds for the reader: it covers them, or they open it whole. A
   * shared copy holds as one a later answer was given (`copyOutcome`).
   */
  private holds(ref: VersionRef, thread?: string): boolean {
    const row = this.rows.get(ref.id);
    return (
      row !== undefined &&
      (this.covered(row, ref.ver, thread) ||
        this.judge(row, ref.ver, false) === 'pass')
    );
  }

  /**
   * Whether a live copy shows the reader its text: they are a member, and each earlier share it counts on (in its chat,
   * or in the agent thread whose answer it shows) holds for them.
   */
  copyShows(copy: ReaderRow): boolean {
    if (this.reader.member !== true || copy.removedAt != null) return false;
    if (
      leavesOut(
        isPlain(copy.sharedFrom) ? copy.sharedFrom.notTo : undefined,
        this.reader,
      )
    )
      return false;
    const on = copyCountedOn(copy);
    if (!on) return false;
    if (on.length === 0) return true;
    const key = `${idOf(copy._id) ?? ''}@`;
    const known = this.coverMemo.get(key);
    if (known !== undefined) return known;
    // Until it is decided, a copy met again on its own way counts on itself.
    this.coverMemo.set(key, false);
    const thread = threadOfCopy(copy);
    const shows = on.every((ref) => this.holds(ref, thread));
    this.coverMemo.set(key, shows);
    return shows;
  }

  /** Whether a copy is in a chat this read happens in, as `consentCovers` takes a share's. */
  private inChatsRead(copy: ReaderRow): boolean {
    const where = idOf(copy.sessionId);
    const chats = this.chatsRead;
    return chats === undefined || where === undefined || chats.has(where);
  }

  /**
   * The live copy that stands for `copy`: itself, or for one taken out the copy that took its place, followed to the
   * end. Only a copy of the same answer in the same chat stands for it, and a version shared again after it was stopped
   * stands for a copy of that version alone.
   */
  standingCopy(copy: ReaderRow): ReaderRow | undefined {
    const { id: original, ver } = copiedFrom(copy) ?? {};
    const seen = new Set<string>();
    let at = copy;
    while (at.removedAt != null) {
      const id = idOf(at.again);
      const next = id === undefined ? undefined : this.rows.get(id);
      if (
        id === undefined ||
        seen.has(id) ||
        !isCopy(next) ||
        original === undefined ||
        copiedFrom(next)?.id !== original ||
        idOf(next.sessionId) !== idOf(copy.sessionId) ||
        (copiedFrom(next)?.ver === copiedFrom(at)?.ver &&
          copiedFrom(next)?.ver !== ver)
      )
        return undefined;
      seen.add(id);
      at = next;
    }
    return at;
  }

  /**
   * A shared copy as something a later answer was given. While it is in the chat, or the copy that took its place is,
   * the members of that chat read its text where they read the chat. Read anywhere else (a fork), or taken out, it is
   * the answer it was made from at the version copied, judged as any earlier answer is, for someone who reads the thread
   * that answer is in: its label says what it used, not whose thread it is.
   */
  private copyOutcome(copy: ReaderRow): Outcome {
    const standing = this.standingCopy(copy);
    if (standing && this.inChatsRead(standing) && this.copyShows(standing))
      return 'pass';
    const from = copiedFrom(copy);
    const original = from && this.rows.get(from.id);
    if (!from || from.ver === '' || !original || isCopy(original))
      return 'parent';
    const reads = this.readsThreadOf(original);
    if (reads === 'parent') return 'parent';
    const outcome = this.judge(original, from.ver, false);
    if (outcome !== 'pass' && outcome !== 'unchecked') return 'parent';
    return reads === 'unchecked' ? 'unchecked' : outcome;
  }

  /**
   * Whether the reader reads the thread an answer that was copied is in: a private thread is its asker's alone, an
   * agent's thread its room's people's who can use the agent. What cannot be said now leaves it unchecked.
   */
  private readsThreadOf(original: ReaderRow): Outcome {
    const id = idOf(original.sessionId);
    if (id === undefined) return 'parent';
    if (this.uploadChats.has(id))
      return this.reader.member === true ? 'pass' : 'parent';
    const thread = this.threads.get(id);
    if (!thread) return thread === null ? 'parent' : 'unchecked';
    const room = idOf(thread.agentRoomId);
    if (room === undefined)
      return idOf(thread.userId) === this.reader.userId ? 'pass' : 'parent';
    const agent = idOf(thread.agentKey);
    const uses = agent === undefined ? false : this.agentUse.get(agent);
    const there = this.uploadChats.has(room)
      ? this.reader.member === true
      : this.chats.get(room);
    if (uses === false || there === false) return 'parent';
    return uses === true && there === true ? 'pass' : 'unchecked';
  }

  /** Whether the reader reads the answer a copy was made from where it is; what cannot be said now is no. */
  readsOriginalOf(copy: ReaderRow): boolean {
    const from = copiedFrom(copy);
    const original = from && this.rows.get(from.id);
    return original !== undefined && this.readsThreadOf(original) === 'pass';
  }

  /**
   * What a copy is judged by beside itself: the copy that took its place, the shares it counts on, and the answer it
   * was made from, which a share's check always reads and a read only where the copy's being there does not decide. A
   * version of '' or from before labels is a row read as it is.
   */
  private behindCopy(copy: ReaderRow): VersionRef[] {
    const on = copyCountedOn(copy) ?? [];
    const refs: VersionRef[] = [...on];
    const again = copy.removedAt == null ? undefined : idOf(copy.again);
    if (again !== undefined) refs.push({ id: again, ver: LEGACY_LABEL_VER });
    const shown =
      copy.removedAt == null &&
      on.length === 0 &&
      this.reader.member === true &&
      this.inChatsRead(copy);
    const original = originalOf(copy);
    if (original && (!shown || this.opts.sharing !== undefined))
      refs.push(original);
    return refs;
  }

  /**
   * `covered` for a row given with its label fields that this judge has not read: what its share asks about is read
   * first, when it asks anything.
   */
  async coveredAlone(row: ReaderRow, ver: string): Promise<boolean> {
    if (!consentCovers(row, ver, this.reader, this.chatsRead)) return false;
    const consent = consentAt(row, ver);
    if (consent?.agents == null && consent?.on == null) return true;
    const id = idOf(row._id);
    if (id === undefined) return false;
    await this.prepare([row], [{ id, ver }]);
    return this.covered(this.rows.get(id) ?? row, ver);
  }

  private judgeVersion(row: ReaderRow, ver: string, own: boolean): Outcome {
    if (isCopy(row)) return this.copyOutcome(row);
    if (this.byClosure && !own) {
      // As an earlier answer, a version is what its closure holds: also once its label has left the row's archive. A
      // version with none (from before labels, given as text) is judged as it is.
      const closure = this.closures.get(closureKey(idOf(row._id) ?? '', ver));
      if (closure)
        return combine([
          this.fromFold(closure.self),
          this.fromFold(closure.rest),
        ]);
    }
    const reader = this.reader;
    const asker = this.askerOf(row);
    const isAsker = asker !== undefined && asker === reader.userId;
    const isNamed = idOf(row.requestedBy) === reader.userId;
    if (row.messageType === 'user_query' || row.messageType === 'note') {
      // A person's own words, quoted: every member reads them. What they quote of an answer is never sent with them.
      return reader.member === true && row.removedAt == null
        ? 'pass'
        : 'parent';
    }
    const { label, state, short } = versionAt(row, ver, own);
    // An answer given from a thread, or after one, stays with who asked, whatever its label says and whoever's model
    // reads it. A share of it is asked about apart (`covered`).
    if (!isAsker && own && row.threadText !== undefined) {
      if (row.threadText !== 'unread') return 'label_incomplete';
      // Its label was not read either: said where the label is not what decides.
      if (
        state === 'legacy' ||
        (this.opts.perRecordOthers === true && this.opts.forModel !== true)
      )
        return 'unchecked';
    }
    // With group chats off, another person's answer reads as before group chats: by the per-record view (the records
    // it cited and read), never by what its label says it used or built on. What a turn's model is given keeps the label.
    if (
      !isAsker &&
      own &&
      this.opts.perRecordOthers === true &&
      this.opts.forModel !== true &&
      state !== 'stale' &&
      state !== 'unknown_version'
    )
      return 'pass';
    if (state === 'legacy') {
      if (isAsker) return 'pass';
      // Before labels: the per-record view for those who could already read the chat, and only for its own text.
      return own &&
        !unlabelledUnderRules(row, this.opts.session) &&
        readBeforeSwitch(reader, this.opts.session, this.opts.switchAt)
        ? 'pass'
        : 'label_missing';
    }
    if (state !== 'ok' || !label) {
      if (!isAsker) return HIDDEN_BY_STATE[state === 'ok' ? 'missing' : state];
      // As an earlier answer, for their own model: what it read is not confirmed, as a record whose check failed.
      return own || this.opts.forModel !== true ? 'pass' : 'sources';
    }
    if (short && !isAsker) return 'label_incomplete';
    if (this.byClosure) {
      // Every earlier version it was given is in its closure; the files its run read are judged as the walk does.
      const closure = this.closures.get(closureKey(idOf(row._id) ?? '', ver));
      if (!closure) return 'parent';
      const files: Outcome[] = [];
      for (const parent of listOf<LabelParent>(label.parents)) {
        if (
          isPlain(parent) &&
          typeof parent.id === 'string' &&
          parent.id !== ''
        )
          continue;
        files.push(this.fileParent(parent, isAsker, own));
      }
      return combine([
        this.direct(label, isAsker, isNamed),
        this.fromFold(closure.rest),
        ...files,
      ]);
    }
    if (this.cut.has(`${idOf(row._id) ?? ''}@${ver}`)) return 'parent';
    return combine([
      this.direct(label, isAsker, isNamed),
      ...this.parents(label, isAsker, own),
    ]);
  }

  /** `ver` of `row` by its own label alone, for a share's check: no deleted source is excused, and nothing it built on counts. */
  directOf(row: ReaderRow, ver: string, own: boolean): Outcome {
    const { label, state, short } = versionAt(row, ver, own);
    if (state !== 'ok' || !label)
      return HIDDEN_BY_STATE[state === 'ok' ? 'missing' : state];
    return short ? 'label_incomplete' : this.direct(label, false, false);
  }

  /**
   * How a record stands for an answer. One published to the reader counts only for an answer that names them as its
   * asker (`isNamed`), whose run read it with their rights: anyone else's may have been read with more.
   */
  private recordState(
    id: string,
    isNamed: boolean,
  ): 'open' | 'closed' | 'unknown' {
    if (this.readable.readable.has(id)) return 'open';
    if (!this.readable.asked.has(id)) return 'unknown';
    if (isNamed && this.readable.published?.has(id) === true) return 'open';
    return isNamed && this.readable.publishedUnread?.has(id) === true
      ? 'unknown'
      : 'closed';
  }

  private direct(
    label: AnswerProvenance,
    isAsker: boolean,
    isNamed: boolean,
  ): Outcome {
    const reader = this.reader;
    const direct: Plain = isPlain(label.direct) ? label.direct : {};
    const outcomes: Outcome[] = [];
    if (listOf<string>(direct.personal).some((p) => p !== reader.userId)) {
      outcomes.push('personal');
    }
    // An administrator's statement about a source is not checked here yet: only the asker reads past it.
    if (listOf(direct.marks).length > 0 && !isAsker) outcomes.push('sources');
    for (const agent of listOf<unknown>(direct.agents)) {
      const key =
        isPlain(agent) && typeof agent.key === 'string' ? agent.key : '';
      const use = this.agentUse.get(key);
      outcomes.push(
        use === true ? 'pass' : use === false ? 'agent' : 'unchecked',
      );
    }
    for (const upload of listOf<unknown>(direct.chat)) {
      const cid =
        isPlain(upload) && typeof upload.conversationId === 'string'
          ? upload.conversationId
          : '';
      if (cid !== '' && this.uploadChats.has(cid) && reader.member === true)
        continue;
      const read = this.chats.get(cid);
      outcomes.push(
        read === true ? 'pass' : read === false ? 'sources' : 'unchecked',
      );
    }
    for (const project of listOf<string>(direct.projects)) {
      const read = this.projects.get(project);
      // The asker keeps an answer whose project was deleted; nobody else does.
      if (read === 'deleted' && isAsker && this.opts.forModel !== true)
        continue;
      outcomes.push(
        read === true
          ? 'pass'
          : read === 'deleted'
            ? 'deleted'
            : read === false
              ? 'sources'
              : 'unchecked',
      );
    }
    const ids = [
      ...listOf<string>(direct.records),
      ...listOf<string>(direct.nodes),
    ];
    const denied: string[] = [];
    let unsettled = false;
    for (const id of ids) {
      const state = this.recordState(id, isNamed);
      if (state === 'open') continue;
      if (state === 'closed') denied.push(id);
      // For the asker's own model a record not confirmed readable is lost, as the history filter leaves it.
      else if (isAsker && this.opts.forModel === true) denied.push(id);
      else unsettled = true;
    }
    if (denied.length > 0) {
      // A deleted record counts for its asker as for anyone: whether they could still open it before is not known.
      outcomes.push(
        denied.every((id) => this.readable.deleted.has(id))
          ? 'deleted'
          : 'sources',
      );
    }
    if (unsettled) outcomes.push('unchecked');
    return combine(outcomes);
  }

  private parents(
    label: AnswerProvenance,
    isAsker: boolean,
    own: boolean,
  ): Outcome[] {
    const outcomes: Outcome[] = [];
    for (const parent of listOf<LabelParent>(label.parents)) {
      if (
        !isPlain(parent) ||
        typeof parent.id !== 'string' ||
        parent.id === ''
      ) {
        outcomes.push(this.fileParent(parent, isAsker, own));
        continue;
      }
      const row = this.rows.get(parent.id);
      if (!row) {
        outcomes.push('parent');
        continue;
      }
      const ver = parent.ver;
      if (parent.mode === 'text' && this.covered(row, ver)) continue;
      // An answer from before labels, read through the reader's own view of it (`settleLegacyText`).
      const before =
        parent.mode === 'text' && ver === LEGACY_LABEL_VER
          ? this.legacyText.get(parent.id)
          : undefined;
      if (before !== undefined) {
        outcomes.push(
          before === 'pass' || before === 'unchecked' ? before : 'parent',
        );
        continue;
      }
      // A version given as text and shared then is kept whole by a closure, never read through (`lostBehind`).
      const shared =
        parent.mode === 'text' && consentAt(row, ver) !== undefined;
      outcomes.push(
        this.asParent(
          row,
          this.judge(row, ver, false),
          shared ? undefined : ver,
        ),
      );
    }
    return outcomes;
  }

  /**
   * How an earlier answer hides a later one: as its parent, whatever hides it. For the reader's own model, one of their
   * own hides it for what it lost (a source, an agent, a person's tool), so a follow-up on an answer whose source they
   * lost is lost to their model too, however deep the chain (`RowVerdict.askerLost`).
   */
  private asParent(row: ReaderRow, outcome: Outcome, ver?: string): Outcome {
    if (outcome === 'pass' || outcome === 'unchecked') return outcome;
    if (this.opts.forModel !== true || !PRIORITY.includes(outcome))
      return 'parent';
    if (this.askerOf(row) === this.reader.userId) return outcome;
    // Someone else's answer it was given (`ver`; a file's writer is not read through, as a closure keeps it): what an
    // answer of the reader's own behind it lost still counts, as its closure folds that in.
    return ver === undefined ? 'parent' : this.lostBehind(row, ver);
  }

  private readonly lostMemo = new Map<string, Outcome>();

  /**
   * What the reader's own answers behind `ver` of someone else's `row` lost, read as a closure reads its fold
   * (`lostInFold`): through every earlier answer it was given, but a file's writer or a version shared then is read only
   * when it is the reader's own. 'parent' when none lost anything.
   */
  private lostBehind(row: ReaderRow, ver: string): Outcome {
    const key = `${idOf(row._id) ?? ''}@${ver}`;
    const known = this.lostMemo.get(key);
    if (known !== undefined) return known;
    this.lostMemo.set(key, 'parent');
    const mine = (r: ReaderRow): boolean =>
      this.askerOf(r) === this.reader.userId;
    const outcomes: Outcome[] = [];
    const read = (r: ReaderRow | undefined, v: string): void => {
      if (r) outcomes.push(this.asParent(r, this.judge(r, v, false), v));
    };
    for (const parent of listOf<LabelParent>(
      versionAt(row, ver, false).label?.parents,
    )) {
      if (!isPlain(parent)) continue;
      if (typeof parent.id !== 'string' || parent.id === '') {
        const runId = writingRunOf(parent);
        for (const w of runId === undefined
          ? []
          : (this.writers.get(runId) ?? [])) {
          const wrow = this.rows.get(w.id);
          if (wrow && mine(wrow)) read(wrow, w.ver);
        }
        continue;
      }
      const prow = this.rows.get(parent.id);
      const pver = parent.ver;
      if (!prow || typeof pver !== 'string' || pver === LEGACY_LABEL_VER)
        continue;
      if (
        parent.mode === 'text' &&
        consentAt(prow, pver) !== undefined &&
        (!mine(prow) || this.covered(prow, pver))
      )
        continue;
      read(prow, pver);
    }
    const outcome = combine(outcomes.filter((o) => o !== 'parent'));
    const lost =
      outcome === 'pass' || outcome === 'unchecked' ? 'parent' : outcome;
    this.lostMemo.set(key, lost);
    return lost;
  }

  /**
   * A file the run read, as a parent of `label`: judged by the version of the answer whose run wrote it. A parent that
   * is no file, or a file whose run is not named or not found in the chats read, passes only for the asker's own run.
   */
  private fileParent(parent: unknown, isAsker: boolean, own: boolean): Outcome {
    if (!isPlain(parent)) return 'parent';
    const runId = writingRunOf(parent);
    const writers = runId === undefined ? [] : (this.writers.get(runId) ?? []);
    if (writers.length === 0) {
      // A file whose writing run is not named or not found here: its asker's own run read it. One named with no run
      // that was written before the rules started is judged as an answer from then (`settleLegacyFiles`).
      const file = runId === undefined ? legacyFileOf(parent) : undefined;
      const before = file
        ? this.legacyFiles.get(legacyFileKey(file))
        : undefined;
      return own && isAsker
        ? 'pass'
        : before === 'pass' || before === 'unchecked'
          ? before
          : 'parent';
    }
    // A file holds what the run that wrote it read: the version that run wrote is judged as any parent is.
    const outcomes: Outcome[] = [];
    for (const writer of writers) {
      const row = this.rows.get(writer.id);
      outcomes.push(
        row ? this.asParent(row, this.judge(row, writer.ver, false)) : 'parent',
      );
    }
    return combine(outcomes);
  }

  // ---- closures ----

  /** Whose a part of a closure is, as the chat read says (a row that names no asker is its chat owner's). */
  private askerOfKey(key: string): string | undefined {
    if (key.startsWith('u:')) return key.slice(2);
    const sessionId = key.slice(2);
    return this.ownerOfSession({
      sessionId: sessionId === '' ? undefined : sessionId,
    });
  }

  /**
   * How a fold fares for the reader as earlier answers of a row: it fails when anything in it does, and is unchecked
   * when something in it cannot be settled now. Every part is judged as the walk judges the version it came from.
   */
  private fromFold(fold: Fold): Outcome {
    const reader = this.reader;
    // For the reader's own model, what an answer of their own lost is read first and wins: nothing else may hide it.
    const lost = this.opts.forModel === true ? this.lostInFold(fold) : 'pass';
    if (lost !== 'pass') return lost;
    if (fold.broken) return 'parent';
    for (const p of fold.personal) if (p !== reader.userId) return 'parent';
    let unchecked = false;
    const add = (outcome: Outcome): boolean => {
      if (outcome === 'pass') return true;
      if (outcome === 'unchecked' || outcome === 'check_failed') {
        unchecked = true;
        return true;
      }
      return false;
    };
    for (const [key, part] of fold.askers) {
      const asker = this.askerOfKey(key);
      const isAsker = asker !== undefined && asker === reader.userId;
      if ((part.unsure || part.marks) && !isAsker) return 'parent';
      for (const id of part.ids) {
        const state = this.recordState(id, key === `u:${reader.userId}`);
        if (state === 'open') continue;
        if (state === 'closed') return 'parent';
        if (isAsker && this.opts.forModel === true) return 'parent';
        unchecked = true;
      }
      for (const pid of part.projects) {
        const read = this.projects.get(pid);
        // The asker keeps an answer whose project was deleted; nobody else does.
        if (read === 'deleted' && isAsker && this.opts.forModel !== true)
          continue;
        const outcome =
          read === true ? 'pass' : read === undefined ? 'unchecked' : 'parent';
        if (!add(outcome)) return 'parent';
      }
    }
    for (const key of fold.agents) {
      const use = this.agentUse.get(key);
      if (!add(use === true ? 'pass' : use === false ? 'parent' : 'unchecked'))
        return 'parent';
    }
    for (const cid of fold.uploads) {
      if (cid !== '' && this.uploadChats.has(cid) && reader.member === true)
        continue;
      const read = this.chats.get(cid);
      if (
        !add(read === true ? 'pass' : read === false ? 'parent' : 'unchecked')
      )
        return 'parent';
    }
    for (const ref of fold.rows.values()) {
      const row = this.rows.get(ref.id);
      if (!row) return 'parent';
      if (isCopy(row)) {
        if (!add(this.copyOutcome(row))) return 'parent';
        continue;
      }
      const type = row.messageType;
      if (type === 'user_query' || type === 'note') {
        // A question or a note: its members read it while it is there.
        if (reader.member !== true || row.removedAt != null) return 'parent';
        continue;
      }
      if (!add(this.judge(row, ref.ver, false))) return 'parent';
    }
    for (const runId of fold.files) {
      const writers = this.writers.get(runId) ?? [];
      if (writers.length === 0) return 'parent';
      for (const writer of writers) {
        const row = this.rows.get(writer.id);
        if (!row || !add(this.judge(row, writer.ver, false))) return 'parent';
      }
    }
    // A file saved before the rules, as an earlier answer's: who could read its chat then (`settleLegacyFiles`).
    for (const key of fold.legacyFiles)
      if (!add(this.legacyFiles.get(key) ?? 'parent')) return 'parent';
    // A share covers the reader only in the chats this read happens in (`chatsRead`), as the walk asks it: a fork
    // judging the room's rows is covered by no share given in the room.
    for (const ref of fold.alts.values()) {
      const row = this.rows.get(ref.id);
      if (!row) return 'parent';
      // Shared with the reader at the version given: its text is theirs, and nothing it was built on counts.
      if (this.covered(row, ref.ver)) continue;
      if (!add(this.judge(row, ref.ver, false))) return 'parent';
    }
    for (const id of fold.legacy) {
      const row = this.rows.get(id);
      if (!row) return 'parent';
      if (this.covered(row, LEGACY_LABEL_VER)) continue;
      const before = this.legacyText.get(id);
      if (!add(before ?? this.judge(row, LEGACY_LABEL_VER, false)))
        return 'parent';
    }
    return unchecked ? 'unchecked' : 'pass';
  }

  /**
   * What the reader's own answers in a fold lost, for their own model: a source they can no longer open (or, as their
   * model reads it, one deleted or not confirmed), an agent, a person's tool, an upload's chat, or an earlier answer of
   * their own that lost one. 'pass' when none did.
   */
  private lostInFold(fold: Fold): Outcome {
    const reader = this.reader;
    const outcomes: Outcome[] = fold.unread ? ['sources'] : [];
    for (const [key, part] of fold.askers) {
      if (this.askerOfKey(key) !== reader.userId) continue;
      // A version of their own whose label cannot be read, or that the cap dropped: what it read cannot be told.
      if (part.unread) outcomes.push('sources');
      outcomes.push(
        this.direct(asLabel(part), true, key === `u:${reader.userId}`),
      );
    }
    const judged = (ref: VersionRef, covered: boolean): void => {
      const row = this.rows.get(ref.id);
      if (!row || this.askerOf(row) !== reader.userId || covered) return;
      const outcome = this.asParent(row, this.judge(row, ref.ver, false));
      if (outcome !== 'parent') outcomes.push(outcome);
    };
    for (const ref of fold.alts.values()) {
      const row = this.rows.get(ref.id);
      judged(ref, row !== undefined && this.covered(row, ref.ver));
    }
    for (const runId of fold.files)
      for (const writer of this.writers.get(runId) ?? []) judged(writer, false);
    const outcome = combine(outcomes);
    return outcome === 'pass' || outcome === 'unchecked' ? 'pass' : outcome;
  }

  /** Rows read to make closures in this read. */
  private closureRows = 0;

  /**
   * The closures this read judges by: of each version to judge, and of every version the judging reaches through a
   * share it may check or a file it follows, with the rows it reads as they are. Returns every fold the judging asks
   * about; undefined when a closure cannot be had (the walk then decides the read).
   */
  private async loadClosures(
    rows: readonly ReaderRow[],
    versions: readonly VersionRef[],
  ): Promise<Fold[] | undefined> {
    const orgId = this.reader.orgId;
    let wanted: VersionRef[] = [];
    for (const row of rows) {
      const id = idOf(row._id);
      if (id === undefined || !isLabelledType(row)) continue;
      wanted.push({ id, ver: versionOf(this.rows.get(id) as ReaderRow) });
    }
    wanted.push(...versions);
    const reached = new Set(wanted.map((r) => closureKey(r.id, r.ver)));
    const folds: Fold[] = [];
    // Rows read as they are, whose copies and shares from before labels were followed.
    const looked = new Set<string>();
    const given = rows.filter(isCopy).map((row) => idOf(row._id));
    for (let round = 0; wanted.length > 0 || round === 0; round += 1) {
      if (round >= CLOSURE_ROUNDS_MAX) return undefined;
      if (!(await this.makeClosures(wanted))) return undefined;
      const next: VersionRef[] = [];
      const unread = new Set<string>();
      if (round === 0)
        for (const id of given) if (id !== undefined) unread.add(id);
      const runIds = new Set<string>();
      const reach = (ref: VersionRef): void => {
        const key = closureKey(ref.id, ref.ver);
        if (reached.has(key)) return;
        reached.add(key);
        next.push(ref);
      };
      for (const ref of wanted) {
        const closure = this.closures.get(closureKey(ref.id, ref.ver));
        // A version of a row that does not exist: judged where it is named.
        if (!closure) continue;
        for (const fold of [closure.self, closure.rest]) {
          folds.push(fold);
          for (const alt of fold.alts.values()) {
            // Read as it is now: whether its share covers the reader.
            unread.add(alt.id);
            reach(alt);
          }
          // Read as it is now: whether a share check stops at it.
          for (const held of fold.held.values()) unread.add(held.id);
          for (const r of fold.rows.values()) unread.add(r.id);
          for (const id of fold.legacy) unread.add(id);
          for (const runId of fold.files) {
            const known = this.writers.get(runId);
            // Writers this judge found before (the share check's walk finds them too) still need their closures.
            if (known === undefined) runIds.add(runId);
            else for (const writer of known) reach(writer);
          }
        }
      }
      // What a share counts on, and what a copy is judged by, is read as it is and judged as an earlier version
      // (`covered`, `copyOutcome`).
      const named = (ref: VersionRef): void => {
        unread.add(ref.id);
        if (ref.ver !== '' && ref.ver !== LEGACY_LABEL_VER) reach(ref);
      };
      await this.readAsTheyAre(unread);
      for (const ref of wanted) {
        const row = this.rows.get(ref.id);
        if (row) for (const on of sharesCountedOn(row, ref.ver)) named(on);
      }
      for (let hop = 0; hop < CLOSURE_ROUNDS_MAX; hop += 1) {
        await this.readAsTheyAre(unread);
        const others = [...unread].filter((id) => !looked.has(id));
        if (others.length === 0) break;
        for (const id of others) {
          looked.add(id);
          const row = this.rows.get(id);
          if (!row) continue;
          const refs = isCopy(row)
            ? this.behindCopy(row)
            : sharesCountedOn(row, LEGACY_LABEL_VER);
          for (const ref of refs) named(ref);
        }
      }
      if (runIds.size > 0) {
        for (const writer of await this.loadWriters(
          orgId,
          [...runIds],
          this.given,
        ))
          reach(writer);
      }
      wanted = next;
    }
    const store = this.deps.closures;
    if (store) {
      // Whether a version restricts nobody is read with the shares of the rows of its tree now.
      const chats = new Set<string>();
      for (const closure of this.closures.values())
        if (closure.pub.below)
          for (const chat of closure.pub.chats) chats.add(chat);
      if (!(await this.loadShares(store, [...chats]))) return undefined;
    }
    return folds;
  }

  /** Reads the rows of `ids` not read yet, as they are stored. */
  private async readAsTheyAre(ids: Iterable<string>): Promise<void> {
    const toRead = [...ids].filter((id) => !this.rows.has(id));
    if (toRead.length === 0) return;
    for (const [id, row] of await this.load(this.reader.orgId, toRead))
      if (!this.rows.has(id)) this.rows.set(id, row);
  }

  /**
   * Makes the closure of each of `refs` this read does not have yet, from its row and the closures of the versions it
   * was given, reading rows a level at a time only where a closure is not known. False when one cannot be made: too
   * many rows to read, or versions that name each other.
   */
  private async makeClosures(refs: readonly VersionRef[]): Promise<boolean> {
    const store = this.deps.closures;
    const rowsMax = this.opts.closureRowsMax ?? CLOSURE_ROWS_MAX;
    const needs = new Map<string, { ref: VersionRef; deps: string[] }>();
    let frontier = refs.filter(
      (r) => !this.closures.has(closureKey(r.id, r.ver)),
    );
    // Another read of this process making these closures now: theirs are taken when it is done.
    const waits = store ? this.beingMade(frontier) : [];
    if (store && waits.length > 0) {
      await Promise.all(waits);
      await this.fromStore(store, frontier);
      frontier = frontier.filter(
        (r) => !this.closures.has(closureKey(r.id, r.ver)),
      );
    }
    const finish = store ? this.making(frontier) : undefined;
    try {
      return await this.makeNew(frontier, needs, rowsMax, store);
    } finally {
      finish?.();
    }
  }

  /** `makeClosures` for versions no read of this process is making. */
  private async makeNew(
    start: VersionRef[],
    needs: Map<string, { ref: VersionRef; deps: string[] }>,
    rowsMax: number,
    store: ClosureStore | undefined,
  ): Promise<boolean> {
    const orgId = this.reader.orgId;
    let frontier = start;
    while (frontier.length > 0) {
      if (store) await this.fromStore(store, frontier);
      const open = frontier.filter(
        (r) => !this.closures.has(closureKey(r.id, r.ver)),
      );
      const unread = [
        ...new Set(open.map((r) => r.id).filter((id) => !this.rows.has(id))),
      ];
      if (unread.length > 0) {
        this.closureRows += unread.length;
        if (this.closureRows > rowsMax) return false;
        for (const [id, row] of await this.load(orgId, unread))
          this.rows.set(id, row);
      }
      const next: VersionRef[] = [];
      const legacy = new Set<string>();
      for (const ref of open) {
        const key = closureKey(ref.id, ref.ver);
        if (needs.has(key) || this.closures.has(key)) continue;
        const row = this.rows.get(ref.id);
        if (!row) continue;
        const deps: string[] = [];
        const label = this.parentLabelOf(row, ref.ver);
        for (const parent of listOf<LabelParent>(label?.parents)) {
          if (!isPlain(parent) || typeof parent.id !== 'string') continue;
          if (parent.id === '' || typeof parent.ver !== 'string') continue;
          if (parent.mode === 'text' && parent.ver === LEGACY_LABEL_VER) {
            if (!this.rows.has(parent.id)) legacy.add(parent.id);
            continue;
          }
          deps.push(closureKey(parent.id, parent.ver));
          next.push({ id: parent.id, ver: parent.ver });
        }
        needs.set(key, { ref, deps });
      }
      if (legacy.size > 0) {
        const toRead = [...legacy].filter((id) => !this.rows.has(id));
        this.closureRows += toRead.length;
        if (this.closureRows > rowsMax) return false;
        for (const [id, row] of await this.load(orgId, toRead))
          if (!this.rows.has(id)) this.rows.set(id, row);
      }
      frontier = next.filter(
        (r) => !this.closures.has(closureKey(r.id, r.ver)),
      );
    }
    // Each closure once those it builds on are made: parents first. What is never ready names itself through others.
    const waiting = new Map<string, number>();
    const dependents = new Map<string, string[]>();
    const ready: string[] = [];
    for (const [key, { deps }] of needs) {
      const open = [...new Set(deps)].filter((d) => needs.has(d));
      waiting.set(key, open.length);
      for (const d of open) {
        const list = dependents.get(d) ?? [];
        list.push(key);
        dependents.set(d, list);
      }
      if (open.length === 0) ready.push(key);
    }
    if (store && needs.size > 0) {
      // A share decides whether a version given as text is folded in: read where those versions sit.
      const chats = new Set<string>();
      for (const { deps } of needs.values()) {
        for (const dep of deps) {
          const id = dep.slice(0, dep.indexOf('@'));
          const chat =
            this.closures.get(dep)?.sessionId ??
            idOf(this.rows.get(id)?.sessionId);
          if (chat !== undefined) chats.add(chat);
        }
      }
      if (!(await this.loadShares(store, [...chats]))) return false;
    }
    const made: Closure[] = [];
    while (ready.length > 0) {
      const key = ready.pop() as string;
      const need = needs.get(key);
      if (!need) continue;
      const closure = this.closureOf(need.ref);
      this.closures.set(key, closure);
      made.push(closure);
      for (const child of dependents.get(key) ?? []) {
        const left = (waiting.get(child) ?? 0) - 1;
        waiting.set(child, left);
        if (left === 0) ready.push(child);
      }
    }
    if (made.length !== needs.size) return false;
    if (store && made.length > 0) await this.keep(store, made);
    return true;
  }

  /** The label of `ver` of a row as an earlier answer; none for a copy, question or note, or one not relied on. */
  private parentLabelOf(
    row: ReaderRow,
    ver: string,
  ): AnswerProvenance | undefined {
    const type = row.messageType;
    if (type === SHARED_ANSWER || type === 'user_query' || type === 'note')
      return undefined;
    return versionAt(row, ver, false).label;
  }

  /**
   * Whether a version given as text was shared when its closure is made: a share can then cover a reader. With closures
   * stored, the shares read for its chat decide (`shares`), so what the closure took account of is exactly what it saw.
   */
  private sharedThen(
    id: string,
    ver: string,
    row: ReaderRow | undefined,
    chat: string | undefined,
  ): boolean {
    if (!this.deps.closures)
      return row !== undefined && consentAt(row, ver) !== undefined;
    return (this.shares.get(chat ?? '') ?? []).some(
      (share) => share.rowId === id && share.ver === ver,
    );
  }

  /** By chat, the shares read for this read's stored closures: each shared version and how it was shared. */
  private readonly shares = new Map<
    string,
    Array<{ rowId: string; ver: string; id: string }>
  >();

  /** The shares of `chats` not read yet in this read; false when they cannot be read. */
  private async loadShares(
    store: ClosureStore,
    chats: readonly string[],
  ): Promise<boolean> {
    const unread = [...new Set(chats)].filter((c) => !this.shares.has(c));
    if (unread.length === 0) return true;
    let rows: readonly ShareMarkRow[];
    try {
      rows = await store.shares(this.reader.orgId, unread);
    } catch (error) {
      closureStoreOutage.failed('shares', this.reader.orgId, error);
      return false;
    }
    closureStoreOutage.answered();
    for (const chat of unread) this.shares.set(chat, []);
    for (const row of rows) {
      const list = this.shares.get(row.sessionId);
      if (!list) continue;
      if (isPlain(row.consent)) this.sharedNow.add(row._id);
      for (const { ver, consent } of sharesOfRow(row))
        list.push({ rowId: row._id, ver, id: shareId(row._id, ver, consent) });
    }
    return true;
  }

  /** Rows of the chats whose shares were read that carry a share on their current version field now. */
  private readonly sharedNow = new Set<string>();

  /**
   * Whether a stored closure took account of every share there is now that could change it: one of a version made
   * before its own, in a chat whose rows it folded in. A share made since of such a version may cover a reader the
   * closure asks too much of, so it is made again.
   */
  private freshStored(closure: Closure): boolean {
    for (const chat of closure.spans) {
      const seen = new Set(closure.seen?.[chat] ?? []);
      for (const share of this.shares.get(chat) ?? []) {
        if (
          share.ver === LEGACY_LABEL_VER ||
          !mayBeBelow(share.ver, closure.ver)
        )
          continue;
        if (!seen.has(share.id)) return false;
      }
    }
    return true;
  }

  /**
   * By chat, the shares a closure made now takes account of: those of its chats it could be changed by, which every
   * closure it folded in took account of too.
   */
  private seenBy(
    closure: Closure,
    inputs: readonly Closure[],
  ): Record<string, string[]> | undefined {
    const out: Record<string, string[]> = {};
    for (const chat of closure.spans) {
      const kept: string[] = [];
      for (const share of this.shares.get(chat) ?? []) {
        if (
          share.ver === LEGACY_LABEL_VER ||
          !mayBeBelow(share.ver, closure.ver)
        )
          continue;
        const missed = inputs.some(
          (input) =>
            input.spans.has(chat) &&
            mayBeBelow(share.ver, input.ver) &&
            !(input.seen?.[chat] ?? []).includes(share.id),
        );
        if (!missed) kept.push(share.id);
      }
      if (kept.length > SHARES_SEEN_MAX) return undefined;
      out[chat] = kept;
    }
    return out;
  }

  /** Stored closures of `refs` this read has not tried yet: the fresh ones join this read's closures. */
  private async fromStore(
    store: ClosureStore,
    refs: readonly VersionRef[],
  ): Promise<void> {
    const orgId = this.reader.orgId;
    const keys = [
      ...new Set(
        refs
          .map((r) => closureKey(r.id, r.ver))
          .filter((k) => !this.closures.has(k) && !this.tried.has(k)),
      ),
    ];
    if (keys.length === 0) return;
    for (const key of keys) this.tried.add(key);
    const found = new Map<
      string,
      { closure: Closure; stored: StoredClosure }
    >();
    const missing: string[] = [];
    for (const key of keys) {
      const cached = closureCache.get(orgId, key);
      if (cached) found.set(key, cached);
      else missing.push(key);
    }
    if (missing.length > 0) {
      // A closure the store cannot give is one this read makes from the labels.
      let docs: ReadonlyMap<string, StoredClosure>;
      try {
        docs = await store.get(orgId, missing);
        closureStoreOutage.answered();
      } catch (error) {
        closureStoreOutage.failed('get', orgId, error);
        docs = new Map();
      }
      const chainKeys = new Set<string>();
      for (const doc of docs.values())
        for (const link of Array.isArray(doc.chain) ? doc.chain : [])
          if (!docs.has(link.key)) chainKeys.add(link.key);
      let chain: ReadonlyMap<string, StoredClosure> = new Map();
      if (chainKeys.size > 0) {
        try {
          chain = await store.get(orgId, [...chainKeys]);
          closureStoreOutage.answered();
        } catch (error) {
          closureStoreOutage.failed('get', orgId, error);
          chain = new Map();
        }
      }
      const all = new Map([...docs, ...chain]);
      for (const [key, doc] of docs) {
        const closure = closureFromStored(doc, all);
        if (!closure) continue;
        found.set(key, { closure, stored: doc });
        closureCache.set(orgId, key, closure, doc);
      }
    }
    if (found.size === 0) return;
    const chats = new Set<string>();
    for (const { closure } of found.values())
      for (const chat of closure.spans) chats.add(chat);
    if (!(await this.loadShares(store, [...chats]))) return;
    for (const [key, { closure, stored }] of found) {
      if (!this.freshStored(closure)) {
        closureCache.drop(orgId, key);
        continue;
      }
      this.closures.set(key, closure);
      this.closureDocs.set(key, stored);
    }
  }

  /** Keys this read looked for in the store. */
  private readonly tried = new Set<string>();
  /** The stored form of each closure this read took from the store or stored: what a new one may be built on. */
  private readonly closureDocs = new Map<string, StoredClosure>();

  /** Stores the closures this read made, each built on the largest stored closure it folded in whole. */
  private async keep(
    store: ClosureStore,
    made: readonly Closure[],
  ): Promise<void> {
    const orgId = this.reader.orgId;
    const at = new Date(this.deps.now());
    const docs: StoredClosure[] = [];
    for (const closure of made) {
      const inputs = closure.folded
        .map((key) => this.closures.get(key))
        .filter((c): c is Closure => c !== undefined);
      const seen = this.seenBy(closure, inputs);
      if (!seen) continue;
      closure.seen = seen;
      let base: { stored: StoredClosure; closure: Closure } | undefined;
      let largest = -1;
      for (const input of inputs) {
        const stored = this.closureDocs.get(closureKey(input.id, input.ver));
        if (!stored || stored.chain.length + 1 > CHAIN_MAX) continue;
        if (input.weight <= largest) continue;
        largest = input.weight;
        base = { stored, closure: input };
      }
      const doc = storedClosure(orgId, closure, seen, base, at);
      docs.push(doc);
      this.closureDocs.set(doc._id, doc);
    }
    if (docs.length === 0) return;
    try {
      await store.put(orgId, docs);
      closureStoreOutage.answered();
    } catch (error) {
      // Not kept: the next read that needs them makes them again.
      closureStoreOutage.failed('put', orgId, error);
      return;
    }
    for (const doc of docs) {
      const closure = this.closures.get(doc._id);
      if (closure) closureCache.set(orgId, doc._id, closure, doc);
    }
  }

  /** What the reads of this process already making any of `refs` will be done by. */
  private beingMade(refs: readonly VersionRef[]): Array<Promise<void>> {
    const orgId = this.reader.orgId;
    return [
      ...new Set(
        refs
          .map((r) =>
            closuresBeingMade.get(`${orgId}:${closureKey(r.id, r.ver)}`),
          )
          .filter((w): w is Promise<void> => w !== undefined),
      ),
    ];
  }

  /** Marks `refs` as being made by this read until the returned function is called. */
  private making(refs: readonly VersionRef[]): () => void {
    const orgId = this.reader.orgId;
    let finish: () => void = () => undefined;
    const done = new Promise<void>((resolve) => {
      finish = resolve;
    });
    const keys = refs
      .map((r) => `${orgId}:${closureKey(r.id, r.ver)}`)
      .filter((k) => !closuresBeingMade.has(k));
    for (const key of keys) closuresBeingMade.set(key, done);
    return () => {
      for (const key of keys) {
        if (closuresBeingMade.get(key) === done) closuresBeingMade.delete(key);
      }
      finish();
    };
  }

  /**
   * The closure of `ref`: the version's own label as an earlier answer (`self`), and everything the versions it was
   * given bring (`rest`), made from their closures, which are made first.
   */
  private closureOf(ref: VersionRef): Closure {
    const row = this.rows.get(ref.id) as ReaderRow;
    const sessionId = idOf(row.sessionId);
    const self = new Fold();
    const rest = new Fold();
    const folded: string[] = [];
    const closure: Closure = {
      id: ref.id,
      ver: ref.ver,
      ...(sessionId !== undefined && { sessionId }),
      self,
      rest,
      folded,
      weight: 0,
      spans: rest.spans,
      pub: { self: false, below: false, rows: [], chats: [] },
    };
    const type = row.messageType;
    if (type === SHARED_ANSWER || type === 'user_query' || type === 'note') {
      // Read only while it is there, by members: judged as it is then.
      self.addRow(ref);
      return { ...closure, weight: self.size };
    }
    const responder = idOf(row.respondingAgentKey);
    if (responder !== undefined) self.responders.add(responder);
    const { label, state, short } = versionAt(row, ref.ver, false);
    const asker = askerKey(
      idOf(row.requestedBy) ?? idOf(row.senderId),
      sessionId,
    );
    if (state !== 'ok' || !label) {
      // Its asker reads past it; nobody else does, and nothing behind it is read.
      const part = self.part(asker);
      part.unsure = true;
      part.unread = state !== 'legacy';
      return { ...closure, weight: self.size };
    }
    const direct: Plain = isPlain(label.direct) ? label.direct : {};
    const part = self.part(asker);
    // Kept for its asker by its own steps; what the label names still holds for them.
    if (short) part.unsure = true;
    for (const id of listOf<unknown>(direct.records))
      if (typeof id === 'string') part.ids.add(id);
    for (const id of listOf<unknown>(direct.nodes))
      if (typeof id === 'string') part.ids.add(id);
    if (listOf(direct.marks).length > 0) part.marks = true;
    for (const p of listOf<unknown>(direct.personal))
      if (typeof p === 'string') {
        self.personal.add(p);
        part.personal.add(p);
      }
    for (const a of listOf<unknown>(direct.agents))
      if (isPlain(a) && typeof a.key === 'string') {
        self.agents.add(a.key);
        part.agents.add(a.key);
      }
    for (const c of listOf<unknown>(direct.chat))
      if (isPlain(c) && typeof c.conversationId === 'string') {
        self.uploads.add(c.conversationId);
        part.uploads.add(c.conversationId);
      }
    for (const p of listOf<unknown>(direct.projects))
      if (typeof p === 'string') part.projects.add(p);
    if (listOf(direct.saVrids).length > 0) self.service = true;
    const parents = listOf<unknown>(label.parents);
    const candidates: Closure[] = [];
    for (const parent of parents) {
      if (!isPlain(parent)) {
        rest.broken = true;
        continue;
      }
      if (typeof parent.id !== 'string' || parent.id === '') {
        // A file: judged by its writer, found in the chats the read covers; one saved before the rules, which no run
        // wrote, by who could read its chat then, at each read.
        const runId = writingRunOf(parent);
        const file = runId === undefined ? legacyFileOf(parent) : undefined;
        if (file) self.legacyFiles.add(legacyFileKey(file));
        else if (runId === undefined) self.broken = true;
        else self.files.add(runId);
        continue;
      }
      const prow = this.rows.get(parent.id);
      const pver = parent.ver;
      const below =
        typeof pver === 'string'
          ? this.closures.get(closureKey(parent.id, pver))
          : undefined;
      // A version whose closure is stored was there when it was made; rows are never deleted from under a later one.
      if ((!prow && !below) || typeof pver !== 'string') {
        rest.broken = true;
        continue;
      }
      const psession = below?.sessionId ?? idOf(prow?.sessionId);
      if (parent.mode === 'text' && pver === LEGACY_LABEL_VER) {
        if (!prow) rest.broken = true;
        else rest.legacy.add(parent.id);
        continue;
      }
      if (
        parent.mode === 'text' &&
        this.sharedThen(parent.id, pver, prow, psession)
      ) {
        rest.addAlt({ id: parent.id, ver: pver });
        if (psession !== undefined) rest.spans.add(psession);
        continue;
      }
      if (!below) {
        rest.broken = true;
        continue;
      }
      if (this.sharedThen(parent.id, pver, prow, psession))
        rest.addHeld({ id: parent.id, ver: pver });
      candidates.push(below);
    }
    // The largest first: a parent folded into one already taken is inside it whole, and is never built.
    candidates.sort((a, b) => b.weight - a.weight);
    const inside = new Set<string>();
    for (const c of candidates) {
      const key = closureKey(c.id, c.ver);
      folded.push(key);
      if (inside.has(key)) continue;
      rest.merge(c.self);
      rest.merge(c.rest);
      if (c.sessionId !== undefined) rest.spans.add(c.sessionId);
      inside.add(key);
      for (const k of c.folded) inside.add(k);
    }
    if (rest.size > CLOSURE_IDS_MAX) {
      // Too much to keep: read as a version whose earlier answers could not all be read.
      const cut = new Fold();
      cut.broken = true;
      // Whose answers it dropped is kept: their own models read them as lost (`lostInFold`), as what they read is unknown.
      for (const key of rest.askers.keys()) cut.part(key).unread = true;
      // A file or a version shared then it dropped names no asker here: every asker's own model counts it as lost.
      cut.unread = rest.unread || rest.files.size > 0 || rest.alts.size > 0;
      closure.rest = cut;
      closure.spans = cut.spans;
    }
    closure.weight = self.size + closure.rest.size;
    closure.pub = this.pubPartOf(label, parents);
    if (short) closure.pub.self = false;
    return closure;
  }

  /**
   * Whether `label` restricts nobody by what is stored: its own conditions as an earlier answer, and every
   * version below it; the rows of that tree are read again for a share when the mark is asked (`pubAt`).
   */
  private pubPartOf(
    label: AnswerProvenance,
    parents: readonly unknown[],
  ): Closure['pub'] {
    // `label` passed its check as a parent's (`versionAt`): complete, and its fields of the types they name.
    const direct: Plain = isPlain(label.direct) ? label.direct : {};
    const self =
      label.complete &&
      listOf(label.incomplete).length === 0 &&
      !Object.values(direct).some((ids) => listOf(ids).length > 0) &&
      (parents.length > 0 || label.pub);
    const not: Closure['pub'] = { self, below: false, rows: [], chats: [] };
    const rows = new Set<string>();
    const chats = new Set<string>();
    for (const parent of parents) {
      if (!isPlain(parent) || typeof parent.id !== 'string') return not;
      // What reached the run through someone else's share, or an artifact, was never the sender's to send.
      if (parent.mode === 'grant' || parent.mode === 'preswitch') return not;
      if (typeof parent.artifactId === 'string' && parent.artifactId !== '')
        return not;
      const below =
        typeof parent.ver === 'string'
          ? this.closures.get(closureKey(parent.id, parent.ver))
          : undefined;
      if (!below || !below.pub.self || !below.pub.below) return not;
      rows.add(parent.id);
      if (below.sessionId !== undefined) chats.add(below.sessionId);
      for (const id of below.pub.rows) rows.add(id);
      for (const chat of below.pub.chats) chats.add(chat);
      if (rows.size > PUB_ROWS_MAX) return not;
    }
    return { self, below: true, rows: [...rows], chats: [...chats] };
  }

  /**
   * Whether `ver` of `row` restricts nobody, by its closure: its own label as read now, and every row of the tree
   * below it, none shared now.
   */
  private pubByClosure(row: ReaderRow, ver: string, own: boolean): boolean {
    if (row.consent != null) return false;
    const { state, label, short } = versionAt(row, ver, own);
    if (state !== 'ok' || short || !label?.complete) return false;
    if (listOf(label.incomplete).length > 0) return false;
    const direct: Plain = isPlain(label.direct) ? label.direct : {};
    if (Object.values(direct).some((ids) => listOf(ids).length > 0))
      return false;
    if (listOf(label.parents).length === 0 && !label.pub) return false;
    const closure = this.closures.get(closureKey(idOf(row._id) ?? '', ver));
    if (!closure?.pub.below) return false;
    if (closure.pub.rows.length === 0) return true;
    if (this.deps.closures) {
      // The rows below were not read: the shares of their chats were (`loadClosures`).
      if (closure.pub.chats.some((c) => !this.shares.has(c))) return false;
      return closure.pub.rows.every((id) => !this.sharedNow.has(id));
    }
    return closure.pub.rows.every((id) => {
      const below = this.rows.get(id);
      return below !== undefined && below.consent == null;
    });
  }

  /**
   * Whether each of `viewers` may read `ver` of `row` whole, as `fullOK` says, after this judge read the row (the share
   * check's walk): the closures are made once from what was read, and each viewer gets their own access request, a few
   * at a time.
   */
  async openFor(
    viewers: readonly Reader[],
    row: ReaderRow,
    ver: string,
  ): Promise<boolean[]> {
    const id = idOf(row._id);
    const folds =
      id === undefined ? undefined : await this.loadClosures([], [{ id, ver }]);
    const own = ver === versionOf(row);
    return eachAtMost(viewers, PEOPLE_AT_ONCE, async (viewer) => {
      if (!folds)
        return fullOK(viewer, row, ver, {
          session: this.opts.session,
          deps: this.deps,
        });
      const judge = this.judgeFor(
        asMember(viewer, this.opts.session, undefined),
      );
      await judge.settle([], folds);
      return judge.judge(row, ver, own) === 'pass';
    });
  }

  /**
   * The share check (`widenOK`) of `ver` of `row` by its asker, from its closure, as the walk of every version behind it
   * answers it: undefined when it may be shared, the refusal otherwise; 'walk' when only the labels say. A share in its
   * chat comes here only past `needsWalk`; `room` is the chat it reaches whoever reads (`roomSharedIn`).
   */
  widenByClosures(
    row: ReaderRow,
    ver: string,
    scope: 'chat' | 'outside',
    room?: string,
  ): WidenResult | undefined | 'walk' {
    if (!this.byClosure) return 'walk';
    const { label, state, short } = versionAt(row, ver, ver === versionOf(row));
    if (state !== 'ok' || short || !label) return NOT_WIDENABLE;
    const direct: Plain = isPlain(label.direct) ? label.direct : {};
    // Outside the chat an agent's work is the walk's to judge: its record, and who may use it (`walkOutside`).
    if (
      scope === 'outside' &&
      (listOf(direct.saVrids).length > 0 ||
        listOf<unknown>(direct.agents).length > 0)
    )
      return 'walk';
    const closure = this.closures.get(closureKey(idOf(row._id) ?? '', ver));
    if (!closure) return 'walk';
    const folds = [closure.self, closure.rest];
    if (scope === 'outside') {
      const seen = new Set<string>([closureKey(closure.id, closure.ver)]);
      for (let i = 0; i < folds.length; i += 1) {
        for (const alt of folds[i]?.alts.values() ?? []) {
          const key = closureKey(alt.id, alt.ver);
          if (seen.has(key)) continue;
          seen.add(key);
          const altClosure = this.closures.get(key);
          if (!altClosure || !this.rows.has(alt.id)) return 'walk';
          folds.push(altClosure.self, altClosure.rest);
        }
      }
      // So is a file a run read: by the answer that wrote it.
      if (
        folds.some(
          (f) =>
            f.agents.size > 0 ||
            f.service ||
            f.responders.size > 0 ||
            f.files.size > 0,
        )
      )
        return 'walk';
      if (!this.opensWhole(closure.self)) return NOT_WIDENABLE;
    }
    // A question or a note given as text, which a closure keeps by id with the answers from before labels, is read as it
    // is now: in the chat, one every reader of its room reads stops nothing, the walk passing it alike (`walkInChat`).
    const roomReads = (id: string): boolean => {
      const given = this.rows.get(id);
      return (
        scope === 'chat' && given !== undefined && readByTheRoom(given, room)
      );
    };
    // Nothing else refuses a share but as not widenable, in any order: a label not relied on, a file, a copy, any other
    // question or note, an answer from before labels, an earlier row that is gone, or a source its asker cannot open.
    for (const fold of folds) {
      if (fold.broken || fold.files.size > 0 || fold.legacyFiles.size > 0)
        return NOT_WIDENABLE;
      if (fold.rows.size > 0 || [...fold.legacy].some((id) => !roomReads(id)))
        return NOT_WIDENABLE;
      if ([...fold.askers.values()].some((part) => part.unsure))
        return scope === 'chat' && this.legacyShareIn([closure])
          ? 'walk'
          : NOT_WIDENABLE;
      if (!this.opensWhole(fold)) return NOT_WIDENABLE;
    }
    return undefined;
  }

  /**
   * Whether only the labels say how a share of `ver` of `row` in its chat fares: an agent's work, a share or a shared copy
   * is behind it, of which a closure keeps too little (no agent's kind, no skill mark, not what a share or a copy was of).
   */
  needsWalk(row: ReaderRow, ver: string): boolean {
    const closure = this.closures.get(closureKey(idOf(row._id) ?? '', ver));
    return (
      !closure ||
      this.foldNeedsWalk(closure.self) ||
      this.foldNeedsWalk(closure.rest)
    );
  }

  private foldNeedsWalk(fold: Fold): boolean {
    if (fold.agents.size > 0 || fold.service || fold.responders.size > 0)
      return true;
    // A file refuses either way; only its writer's label says whether as an agent's work.
    if (fold.alts.size > 0 || fold.held.size > 0 || fold.files.size > 0)
      return true;
    const named = (id: string): ReaderRow | undefined => this.rows.get(id);
    return (
      [...fold.legacy].some((id) => {
        const row = named(id);
        return (
          row !== undefined &&
          (row.messageType === SHARED_ANSWER ||
            consentAt(row, LEGACY_LABEL_VER) !== undefined)
        );
      }) ||
      [...fold.rows.values()].some(
        (ref) => named(ref.id)?.messageType === SHARED_ANSWER,
      )
    );
  }

  /**
   * Whether a share on a version from before labels may stop the share check inside `closures`. A kept closure does
   * not follow such shares (an owner's one-step consent shares every such answer of a chat at once, which would remake
   * every closure kept there), so one folded whole before it was shared reads as not shared. Where a chat they fold
   * rows of holds such a share now, or its shares were not read, the walk decides, reading each share as it is.
   */
  private legacyShareIn(closures: readonly Closure[]): boolean {
    if (!this.deps.closures) return false;
    for (const closure of closures) {
      for (const chat of closure.spans) {
        const shares = this.shares.get(chat);
        if (shares === undefined) return true;
        if (shares.some((share) => share.ver === LEGACY_LABEL_VER)) return true;
      }
    }
    return false;
  }

  /**
   * Whether the reader can open everything a fold names, as a share's check reads a label (`directOf`): nobody's
   * personal results but theirs, no mark, every source, upload and project, nothing excused and nothing unsettled.
   */
  private opensWhole(fold: Fold): boolean {
    const reader = this.reader;
    for (const p of fold.personal) if (p !== reader.userId) return false;
    for (const part of fold.askers.values()) {
      if (part.marks) return false;
      for (const id of part.ids)
        if (!this.readable.readable.has(id)) return false;
      for (const pid of part.projects)
        if (this.projects.get(pid) !== true) return false;
    }
    for (const cid of fold.uploads) {
      if (cid !== '' && this.uploadChats.has(cid) && reader.member === true)
        continue;
      if (this.chats.get(cid) !== true) return false;
    }
    return true;
  }

  /** A judge of the rows and closures this one read, for another reader: their own checks, nothing read again. */
  private judgeFor(reader: Reader): Judge {
    const judge = new Judge(reader, this.deps, this.opts);
    for (const [id, row] of this.rows) judge.rows.set(id, row);
    for (const [key, closure] of this.closures)
      judge.closures.set(key, closure);
    for (const [runId, writers] of this.writers)
      judge.writers.set(runId, writers);
    for (const [id, thread] of this.threads) judge.threads.set(id, thread);
    judge.given = this.given;
    judge.byClosure = true;
    return judge;
  }

  /** Makes and stores the closures of `rows`' current versions (rows given with their label fields), within its budget. */
  async storeClosuresOf(rows: readonly ReaderRow[]): Promise<void> {
    await this.loadRows(rows);
    const refs: VersionRef[] = [];
    for (const row of rows) {
      const id = idOf(row._id);
      if (id === undefined || !isLabelledType(row)) continue;
      refs.push({ id, ver: versionOf(this.rows.get(id) as ReaderRow) });
    }
    await this.makeClosures(refs);
  }

  /** `rows` and the closures of their versions (and of `versions`), read without asking anyone's access. */
  async prepareLabels(
    rows: readonly ReaderRow[],
    versions: readonly VersionRef[] = [],
  ): Promise<void> {
    if (!(await this.prepareClosures(rows, versions)))
      await this.walkFrom(rows);
  }

  /** What `prepareClosures` read, to be asked about by `settleClosures`. */
  private folds: readonly Fold[] = [];

  /** `rows` and the closures of their versions (and of `versions`), nobody's access asked; false when one can't be had. */
  async prepareClosures(
    rows: readonly ReaderRow[],
    versions: readonly VersionRef[],
  ): Promise<boolean> {
    await this.loadRows(rows);
    const folds = await this.loadClosures(rows, versions);
    if (!folds) return false;
    this.folds = folds;
    this.byClosure = true;
    return true;
  }

  async settleClosures(): Promise<void> {
    await this.settle([], this.folds);
  }
}

/** Rows a write may read to make the closures of the answers it stores; past it, the first read makes them. */
const WRITE_CLOSURE_ROWS_MAX = 200;

/**
 * Makes and stores the closures of answers just written (rows with their label fields), from the stored closures of
 * the versions they were given. Never fails the write: a closure not made here is made by the first read that needs it.
 */
export async function rememberAnswerClosures(
  orgId: string,
  rows: readonly ReaderRow[],
): Promise<void> {
  const deps = configured;
  if (!deps.closures) return;
  const labelled = rows.filter(
    (r) =>
      isLabelledType(r) && idOf(r._id) !== undefined && r.provenance != null,
  );
  if (labelled.length === 0) return;
  try {
    const judge = new Judge({ userId: '', orgId }, deps, {
      labelsLoaded: true,
      closureRowsMax: WRITE_CLOSURE_ROWS_MAX,
    });
    await judge.storeClosuresOf(labelled);
  } catch (error) {
    // The answer is stored already: failing its write now would lose the reply, and the first read that needs the
    // closure makes it. The store's own failures are reported where they happen; this is anything else.
    logger.warn(
      'Answer closures not made at the write; the first read that needs them makes them',
      { orgId, answers: labelled.length, error: messageOf(error) },
    );
  }
}

const verdictOf = (
  outcome: Outcome,
  validUntil: number,
  now: number,
): RowVerdict => {
  if (outcome === 'pass') return { verdict: 'visible', validUntil };
  if (outcome === 'unchecked' || outcome === 'check_failed') {
    return {
      verdict: 'unchecked',
      reason: 'check_failed',
      validUntil: now + UNCHECKED_TTL_MS,
    };
  }
  return { verdict: 'hidden', reason: outcome, validUntil };
};

// ---- the reader's verdicts --------------------------------------------------------------------------------

export interface VisibleRowsOptions {
  /** The reader passed the chat's read guard (a member now), though no share row of their own says so. */
  member?: boolean;
  /** Milliseconds the access check may take for this read. */
  timeoutMs?: number;
  /** Rows already carry their stored label fields. */
  labelsLoaded?: boolean;
  /** Whose rows with no author or asker stored are; the chat's owner unless said. */
  ownerId?: string;
  /** Where the access request goes, when no wiring at start said. */
  appConfig?: AppConfig;
  /** What this request already settled for the reader; the check adds to it, so the per-record view asks nothing twice. */
  known?: Readable;
  /** More ids to settle in the same request (the records the rows name). */
  extraIds?: readonly string[];
  /** Judge every row now, past any stored verdict. */
  fresh?: boolean;
  /** Answers the run just produced: retrieval checked their access, so a check that fails now never hides them from their asker. */
  freshIds?: readonly unknown[];
  /** Agents the caller already knows the reader may use (the agent a sender is running this turn). */
  usableAgents?: readonly string[];
  /**
   * The chats this read happens in, when they are not the session's own: a share given in any other chat covers no
   * one here (`consentCovers`), and an upload to any other chat counts only if the reader may read that chat. A fork
   * deciding what to copy reads the room's rows as the fork will read them.
   */
  chatsRead?: readonly string[];
  deps?: Partial<VisibilityDeps>;
}

const epochDigestFor = async (
  deps: VisibilityDeps,
  reader: Reader,
  session: ReaderSession | undefined,
): Promise<string | undefined> => {
  if (!deps.epochs) return undefined;
  let keys: string[];
  try {
    keys = [
      principalEpochKey(reader.orgId, reader.userId),
      kbEpochKey(reader.orgId),
    ];
  } catch {
    return undefined;
  }
  const epochs = await readEpochs(deps.epochs, keys);
  // An epoch that cannot be read means anything may have changed: nothing is stored or served.
  if (epochs === null) return undefined;
  return epochDigestOf([
    keys.map((k) => epochs.get(k) ?? 0),
    Number(session?.aclVersion ?? 0),
    Number(session?.audienceEpoch ?? 0),
    reader.member === true,
    reader.memberSince ?? '',
    (reader.teamWays ?? []).join(' '),
  ]);
};

/**
 * The parts of one stored row a stored verdict depends on beside the check's digest: its text, its share, whom a
 * share with people names, and who asked for it. A label verdict that comes to read `sourcesGiven` must add it here.
 */
const rowDigest = (row: ReaderRow, asker: string | undefined): string =>
  epochDigestOf([
    labelContentHash(
      typeof row.content === 'string' ? row.content : undefined,
      row.parts,
    ),
    row.consent ?? null,
    row.consentTo ?? null,
    asker ?? null,
    ...(row.threadText === undefined ? [] : [row.threadText]),
    // Its steps are in the hash above.
    row.sourcesRead ?? null,
  ]);

/** A row with the label fields the store holds for it, as `Judge.loadTree` takes them; with none stored, no label and no share. */
const withStoredLabel = (
  given: ReaderRow,
  stored: ReaderRow | undefined,
): ReaderRow =>
  stored
    ? {
        ...given,
        content: stored.content,
        parts: stored.parts,
        labelVer: stored.labelVer,
        provenance: stored.provenance,
        labelHistory: stored.labelHistory,
        consent: stored.consent,
        consentTo: stored.consentTo,
        // A page's row may name no chat; what is kept of the row (its closure) is looked up by it.
        ...(given.sessionId === undefined &&
          stored.sessionId !== undefined && {
            sessionId: stored.sessionId,
          }),
        ...(stored.requestedBy !== undefined && {
          requestedBy: stored.requestedBy,
        }),
        ...(stored.senderId !== undefined && { senderId: stored.senderId }),
        ...(stored.agentUsersOnly !== undefined && {
          agentUsersOnly: stored.agentUsersOnly,
        }),
        threadText: stored.threadText,
        ...(isCopy(stored) && { sharedFrom: stored.sharedFrom }),
        // The stored text's own, like its label; both named, so none stored is known to be none.
        sourcesRead: stored.sourcesRead,
        sourcesGiven: stored.sourcesGiven,
      }
    : {
        ...given,
        provenance: undefined,
        labelHistory: undefined,
        consent: undefined,
        consentTo: undefined,
        threadText: 'unread',
      };

/**
 * The labelled rows with their stored label fields, in one read: a read may have reshaped the rows it passes, and its
 * views leave a share out. A read that fails leaves every row with no label, its asker's alone.
 */
const storedLabelsOf = async (
  deps: VisibilityDeps,
  orgId: string,
  rows: readonly ReaderRow[],
): Promise<ReaderRow[]> => {
  if (rows.length === 0) return [];
  let stored: ReadonlyMap<string, ReaderRow>;
  try {
    stored = await deps.labels(orgId, [
      ...new Set(rows.map((r) => idOf(r._id) as string)),
    ]);
  } catch {
    return rows.map((row) => withStoredLabel(row, undefined));
  }
  return rows.map((row) =>
    withStoredLabel(row, stored.get(idOf(row._id) as string)),
  );
};

interface CardContext {
  /** The cards among the rows, and those a question among them answers, read from the store when not among them. */
  cards: ReadonlyMap<string, ReaderRow>;
  /** The answers and errors of those cards' runs that the rows do not hold, with their stored label fields. */
  answers: ReaderRow[];
}

/**
 * What the rows' cards are judged by: a card follows the answers of its own run, and a question that
 * answers a card follows that card. A feed page holds only what changed, in change order, so either may be missing
 * from it; they are read here, to be judged with the rows in the same access request. A read that fails leaves a card
 * with no answer: its asker's alone.
 */
async function cardContextOf(
  deps: VisibilityDeps,
  orgId: string,
  session: ReaderSession | undefined,
  rows: readonly ReaderRow[],
  labelled: readonly ReaderRow[],
): Promise<CardContext> {
  const cards = new Map<string, ReaderRow>();
  for (const row of rows) {
    const id = idOf(row._id);
    if (id !== undefined && row.messageType === 'tool_call') cards.set(id, row);
  }
  const named = [
    ...new Set(
      rows
        .map(answeredCardOf)
        .filter((id): id is string => id !== undefined && !cards.has(id)),
    ),
  ];
  if (named.length > 0) {
    const loaded = await deps
      .labels(orgId, named)
      .catch(() => new Map<string, ReaderRow>());
    for (const [id, row] of loaded) {
      if (row.messageType === 'tool_call') cards.set(id, row);
    }
  }
  const held = new Set(labelled.map(runOf));
  const runs = new Set<string>();
  const sessions = new Set<string>();
  for (const card of cards.values()) {
    const runId = runOf(card);
    const sessionId = idOf(card.sessionId) ?? idOf(session?._id);
    if (runId === undefined || held.has(runId) || sessionId === undefined)
      continue;
    runs.add(runId);
    sessions.add(sessionId);
  }
  if (runs.size === 0) return { cards, answers: [] };
  const have = new Set(labelled.map((r) => idOf(r._id)));
  const found = await deps
    .runs(orgId, [...sessions], [...runs])
    .catch((): readonly ReaderRow[] => []);
  return {
    cards,
    answers: found.filter((row) => {
      const id = idOf(row._id);
      return (
        id !== undefined &&
        !have.has(id) &&
        isLabelledType(row) &&
        runs.has(runOf(row) ?? '')
      );
    }),
  };
}

/** The chats a check reads rows of: the one read, the room of a thread or of an agent thread, and the rows' own. */
const chatsOf = (
  session: ReaderSession | undefined,
  rows: readonly ReaderRow[],
): string[] =>
  [
    ...new Set(
      [
        idOf(session?._id),
        idOf(session?.parentId),
        idOf(session?.agentRoomId),
        ...rows.map((r) => idOf(r.sessionId)),
      ].filter((id): id is string => id !== undefined),
    ),
  ].sort();

/**
 * What every verdict of a check depends on beside its rows: the reader's epochs, each chat's audience epoch as stored
 * now (a share's change on any answer moves it, so an answer built on that one is judged again too), which chat is read,
 * whose its rows with no asker are, what the caller vouched for, and whether an agent rule can be settled for the reader
 * at all (the agent check calls out as the request's identity: a read with no request behind it leaves the rule
 * unchecked, which a read with one must not be served). Read before the rows, so a change that lands while they are read
 * is never stored under a key from after it. Undefined when any of it cannot be read.
 */
const checkDigestFor = async (
  deps: VisibilityDeps,
  reader: Reader,
  session: ReaderSession | undefined,
  rows: readonly ReaderRow[],
  opts: VisibleRowsOptions,
): Promise<string | undefined> => {
  if (!deps.epochs) return undefined;
  const chats = chatsOf(session, rows);
  const [epochs, audiences] = await Promise.all([
    epochDigestFor(deps, reader, session),
    chats.length === 0
      ? Promise.resolve(new Map<string, number>())
      : deps.audiences(reader.orgId, chats).catch(() => undefined),
  ]);
  if (epochs === undefined || audiences === undefined) return undefined;
  return epochDigestOf([
    epochs,
    chats.map((id) => [id, audiences.get(id) ?? null]),
    [idOf(session?._id), idOf(session?.parentId), idOf(session?.agentRoomId)],
    // A read named as another chat's judges shares as that chat would; its verdicts are never a read of this one's.
    [...(opts.chatsRead ?? [])].sort(),
    opts.ownerId ?? idOf(session?.userId) ?? null,
    timeOf(session?.privacyStampedAt) ?? null,
    timeOf(session?.projectVisibleAt) ?? null,
    [...(opts.usableAgents ?? [])].sort(),
    reader.identity !== undefined,
  ]);
};

/** The turn each row belongs to, by the question that opens it, as the per-record view groups them. */
const turnsOf = (rows: readonly ReaderRow[]): number[] => {
  let turn = 0;
  return rows.map((row) => {
    if (startsTurn(row as ViewerMessage)) turn += 1;
    return turn;
  });
};

interface Judged {
  verdicts: Map<string, RowVerdict>;
  /** The labelled rows as judged, with their stored label fields. */
  rows: ReadonlyMap<string, ReaderRow>;
  /** The answers and copies among the rows with their stored label fields, those of a verdict already stored too. */
  stored?: ReadonlyMap<string, ReaderRow>;
  /** When the privacy rules started, when a row from before labels was judged. */
  switchAt?: number;
  /** No label was read: the per-record view decides every row, as it did before labels. */
  perRecord?: true;
  /** What judged the rows, with every version it read behind them. */
  judge?: Judge;
}

/**
 * Every row shown, to be shaped by the per-record view; nothing asked, nothing stored. Someone else's answer to a card
 * is read only as answered (`cardWithheld`), as the label rule reads it.
 */
const perRecordJudged = (
  reader: Reader,
  rows: readonly ReaderRow[],
  ownerId: string | undefined,
  now: number,
): Judged => {
  const verdicts = new Map<string, RowVerdict>();
  for (const row of rows) {
    const id = idOf(row._id);
    if (id === undefined) continue;
    // A collaborator's turn the harness stored names them by `senderId` alone: theirs, not the owner's.
    const own = rowAuthorOf(row, turnOwnerOf(row, ownerId)) === reader.userId;
    const card =
      answeredCardOf(row) !== undefined ||
      isApprovalAnswer(row) ||
      isUnboundCardAnswer(row);
    verdicts.set(id, {
      verdict: 'visible',
      basis: own ? 'asker' : 'before_labels',
      ...(!own && card && { cardWithheld: true as const }),
      validUntil: now + VERDICT_TTL_MS,
    });
  }
  return { verdicts, rows: new Map(), perRecord: true };
};

/**
 * A read's answers that asks the access service nothing (`Readable.askNoOne`), within `deadline` when given: its
 * reader's store reads keep their bound.
 */
const askingNothing = (deadline?: number): Readable => ({
  ...newReadable(),
  askNoOne: true,
  ...(deadline !== undefined && { deadline }),
});

/**
 * What a check of `reader` depends on. For the reader that stands for every member (`Reader.everyMember`), what they
 * pass of their own is nothing, settled at once (no record, agent, other chat or project), and the per-record view
 * of a turn asks nothing for them: a turn that names a record leaves its answer hidden.
 */
const depsFor = (reader: Reader, deps: VisibilityDeps): VisibilityDeps =>
  reader.everyMember !== true
    ? deps
    : {
        ...deps,
        readable: (_reader, ids) =>
          Promise.resolve({
            readable: new Set<string>(),
            asked: new Set(ids),
            deleted: new Set<string>(),
            failed: false,
            validUntil: deps.now() + VERDICT_TTL_MS,
          }),
        canUseAgent: () => Promise.resolve(false),
        ownsAgent: () => Promise.resolve(false),
        canReadConversation: () => Promise.resolve(false),
        canReadProject: () => Promise.resolve(false),
        perRecordView: (each, rows, ownerId, viewOpts) =>
          deps.perRecordView(each, rows, ownerId, {
            ...viewOpts,
            known: askingNothing(viewOpts.known?.deadline),
          }),
      };

/**
 * The rows kept to the users of some agents (`agentUsersOnlyOf`) that `reader` can't use one of now, or can't be told:
 * not theirs at all (`absent`), whatever else was judged of them. Never a row the reader wrote or asked, nor an answer
 * whose share covers them, whose text they are given. A share covers them here as `Judge.covered` says, by `judge` when
 * the read has one: shared with them (`consentCovers`), they can use every agent it stays with, and every earlier share
 * it counts on holds for them. Without a judge, a share that counts on an earlier one covers nobody here. A row of the
 * turn of an absent row (`inReplyTo` it, in the same read: a card written before its answer, the answer, a failure) goes
 * with it. Who may use an agent is asked once per agent per read; an answer that can't be had counts as no.
 */
async function markAbsent(
  reader: Reader,
  deps: VisibilityDeps,
  rows: readonly ReaderRow[],
  stored: ReadonlyMap<string, ReaderRow>,
  out: Map<string, RowVerdict>,
  ownerId: string | undefined,
  usable: readonly string[] = [],
  judge?: Pick<Judge, 'covered'>,
): Promise<void> {
  const storedOf = (row: ReaderRow): ReaderRow =>
    stored.get(idOf(row._id) ?? '') ?? row;
  const theirs = (row: ReaderRow): boolean =>
    rowAuthorOf(row, ownerId) === reader.userId;
  const candidates = rows.flatMap((row) => {
    const id = idOf(row._id);
    if (id === undefined || theirs(row)) return [];
    const keys = agentUsersOnlyOf(storedOf(row));
    return keys.length === 0 ? [] : [{ id, row, keys }];
  });
  if (candidates.length === 0) return;
  // The share a row's text may reach the reader by, as it stands without its agents: none, or the agents it stays with
  // (undefined when what it names can't be read, so it covers nobody).
  const shareOf = (
    row: ReaderRow,
  ): { agents: readonly string[] | undefined } | undefined => {
    const at = storedOf(row);
    const ver = versionOf(at);
    if (!consentCovers(at, ver, reader)) return undefined;
    const consent = consentAt(at, ver);
    const on = consent && countedOn(consent.on);
    if (!consent || on === undefined || on.length > 0)
      return { agents: undefined };
    return { agents: agentsOfShare(consent) };
  };
  const use = new Map<string, boolean | undefined>(
    usable.map((key) => [key, true]),
  );
  const asked = [
    ...new Set([
      ...candidates.flatMap((m) => m.keys),
      ...(judge
        ? []
        : rows.flatMap((row) =>
            theirs(row) ? [] : (shareOf(row)?.agents ?? []),
          )),
    ]),
  ].filter((key) => !use.has(key));
  // The chats of the rows read: where their agents' work is read.
  const chats = new Set(
    rows.flatMap((row) => {
      const where = idOf(row.sessionId);
      return where === undefined ? [] : [where];
    }),
  );
  const answers = await Promise.all(
    asked.map((key) =>
      deps
        .canUseAgent(reader, key, chats.size > 0 ? chats : undefined)
        .catch(() => undefined),
    ),
  );
  asked.forEach((key, i) => use.set(key, answers[i]));
  const sharedWith = (row: ReaderRow): boolean => {
    if (judge) {
      const at = storedOf(row);
      return judge.covered(at, versionOf(at));
    }
    return shareOf(row)?.agents?.every((key) => use.get(key) === true) === true;
  };
  const own = (row: ReaderRow): boolean => theirs(row) || sharedWith(row);
  const absent = new Set(
    candidates
      .filter(
        ({ row, keys }) =>
          keys.some((key) => use.get(key) !== true) && !sharedWith(row),
      )
      .map(({ id }) => id),
  );
  if (absent.size === 0) return;
  for (const row of rows) {
    const id = idOf(row._id);
    const turn = idOf(row.inReplyTo);
    if (id !== undefined && turn !== undefined && absent.has(turn) && !own(row))
      absent.add(id);
  }
  const validUntil = deps.now() + VERDICT_TTL_MS;
  for (const id of absent)
    out.set(id, {
      verdict: 'hidden',
      reason: 'agent',
      absent: true,
      validUntil,
    });
}

/** A line that added people, naming `userId` among them. */
const addsReader = (
  row: ReaderRow & { systemEvent?: unknown },
  userId: string,
): boolean => {
  const event = row.messageType === 'system' ? row.systemEvent : undefined;
  return (
    isPlain(event) &&
    event.kind === 'member_added' &&
    listOf<unknown>(event.principals).some((p) => idOf(p) === userId)
  );
};

/** A parent that could not be read, or lies past what one read follows: it counts as from before the start. */
const UNREAD_PARENT = '';

/**
 * Of `later` (answers from after the reader's view of the chat starts), those built, at any depth, on a row from before
 * it (`from`): an earlier answer, a question or note, or a file whose writer is, that is not `clear` for them (their
 * own, or shared with them since). A row from after the start passes on what it was built on; a question, note or copy
 * from after it, nothing. What can't be read, or lies past `MAX_PARENT_DEPTH` or `MAX_JUDGED_ROWS`, counts as before.
 * Every version is followed whichever way it was judged (its label, or a closure that folded its parents away).
 */
async function builtBeforeCut(
  reader: Reader,
  deps: VisibilityDeps,
  session: ReaderSession,
  from: number,
  later: readonly ReaderRow[],
  known: ReadonlyMap<string, ReaderRow>,
  clear: (row: ReaderRow, ver: string) => boolean,
): Promise<Set<string>> {
  const rows = new Map(known);
  for (const row of later) {
    const id = idOf(row._id);
    if (id !== undefined && row.provenance !== undefined) rows.set(id, row);
  }
  const read = async (ids: readonly string[]): Promise<void> => {
    const unread = [...new Set(ids)].filter((id) => !rows.has(id));
    if (unread.length === 0) return;
    const loaded = await deps
      .labels(reader.orgId, unread)
      .catch(() => new Map<string, ReaderRow>());
    for (const [id, row] of loaded) rows.set(id, row);
  };
  await read(
    later.flatMap((row) => {
      const id = idOf(row._id);
      return id !== undefined && row.provenance === undefined ? [id] : [];
    }),
  );
  const chats = [
    ...new Set(
      [
        idOf(session._id),
        idOf(session.parentId),
        idOf(session.agentRoomId),
        ...later.map((row) => idOf(row.sessionId)),
      ].filter((id): id is string => id !== undefined),
    ),
  ];
  // By `id@ver`: whether it is (or is built on) a row from before the start, once settled; else what it was given.
  const before = new Map<string, boolean>();
  const parentsOf = new Map<string, string[]>();
  const keyOf = (id: string, ver: string): string => `${id}@${ver}`;
  let frontier = later.flatMap((row) => {
    const id = idOf(row._id);
    return id === undefined
      ? []
      : [{ id, ver: versionOf(rows.get(id) ?? row), own: true }];
  });
  const seen = new Set<string>();
  for (let depth = 0; frontier.length > 0; depth += 1) {
    await read(frontier.map((node) => node.id));
    const next: Array<{ id: string; ver: string; own: boolean }> = [];
    const runs = new Map<string, string[]>();
    for (const node of frontier) {
      const key = keyOf(node.id, node.ver);
      if (seen.has(key)) continue;
      seen.add(key);
      const row = rows.get(node.id);
      if (!row) {
        before.set(key, true);
        continue;
      }
      if (!node.own) {
        // Cleared as the version it was built on: a share of a newer one says nothing of what that one said.
        if (clear(row, node.ver)) {
          before.set(key, false);
          continue;
        }
        const at = timeOf(row.createdAt);
        if (at === undefined || at < from) {
          before.set(key, true);
          continue;
        }
        if (!isLabelledType(row)) {
          before.set(key, false);
          continue;
        }
      }
      const deep =
        depth + 1 < MAX_PARENT_DEPTH &&
        seen.size + next.length < MAX_JUDGED_ROWS;
      const given: string[] = [];
      for (const parent of listOf<LabelParent>(
        versionAt(row, node.ver, node.own).label?.parents,
      )) {
        const runId = isPlain(parent) ? writingRunOf(parent) : undefined;
        if (!deep || !isPlain(parent) || typeof parent.id !== 'string') {
          given.push(UNREAD_PARENT);
        } else if (parent.id !== '') {
          const ver = typeof parent.ver === 'string' ? parent.ver : '';
          given.push(keyOf(parent.id, ver));
          next.push({ id: parent.id, ver, own: false });
        } else if (runId === undefined) {
          given.push(UNREAD_PARENT);
        } else {
          // A file the run read: what the run that wrote it was given, settled below once its writers are read.
          given.push(`run:${runId}`);
          runs.set(runId, []);
        }
      }
      parentsOf.set(key, given);
    }
    if (runs.size > 0) {
      const writers = await deps
        .runs(reader.orgId, chats, [...runs.keys()])
        .catch((): readonly ReaderRow[] => []);
      for (const writer of writers) {
        const id = idOf(writer._id);
        if (id === undefined) continue;
        // Each version a run asked about wrote, as `Judge.loadWriters` reads them: the current one, or one archived
        // on a regenerate or an edit.
        const wrote: Array<{ runId: string; ver: string }> = [];
        const runId = runOf(writer);
        if (runId !== undefined && runs.has(runId))
          wrote.push({ runId, ver: versionOf(writer) });
        for (const entry of listOf<unknown>(writer.labelHistory)) {
          if (
            isPlain(entry) &&
            typeof entry.runId === 'string' &&
            runs.has(entry.runId) &&
            typeof entry.ver === 'string' &&
            entry.ver !== ''
          )
            wrote.push({ runId: entry.runId, ver: entry.ver });
        }
        if (wrote.length === 0) continue;
        if (!rows.has(id)) rows.set(id, writer);
        for (const { runId: run, ver } of wrote) {
          runs.get(run)?.push(keyOf(id, ver));
          next.push({ id, ver, own: false });
        }
      }
      for (const [runId, list] of runs)
        parentsOf.set(`run:${runId}`, list.length > 0 ? list : [UNREAD_PARENT]);
    }
    frontier = next;
  }
  const settle = (key: string, path: Set<string>): boolean => {
    if (key === UNREAD_PARENT) return true;
    const settled = before.get(key);
    if (settled !== undefined) return settled;
    // Labels name only earlier versions; a loop read back is no row from before the start.
    if (path.has(key)) return false;
    const given = parentsOf.get(key);
    if (given === undefined) return true;
    path.add(key);
    const is = given.some((parent) => settle(parent, path));
    path.delete(key);
    before.set(key, is);
    return is;
  };
  const out = new Set<string>();
  for (const row of later) {
    const id = idOf(row._id);
    if (
      id !== undefined &&
      settle(keyOf(id, versionOf(rows.get(id) ?? row)), new Set())
    )
      out.add(id);
  }
  return out;
}

/**
 * The rows from before the reader's view of the chat starts (`VisibilityDeps.joinCut`): not theirs at all (`absent`).
 * Never a row the reader wrote or asked, nor the line that added them, nor an answer shared with them since that start
 * (`sharedSince`), or one the cut keeps, with its turn's question; a share with everyone made before they came is for
 * the people who were there. A row of the turn of an absent row goes with it; so does one that says not when it was
 * written. The one that stands for every member is cut where the newest member's view starts. A cut that can't be read
 * hides every row but the reader's own. An answer from after the start built on a row from before it (`builtBeforeCut`) is there, its question theirs,
 * but hidden as built on something they can't see, with its cards, unless it was shared with them.
 */
async function markBeforeJoin(
  reader: Reader,
  deps: VisibilityDeps,
  session: ReaderSession | undefined,
  rows: readonly ReaderRow[],
  stored: ReadonlyMap<string, ReaderRow>,
  out: Map<string, RowVerdict>,
  ownerId: string | undefined,
  known: ReadonlyMap<string, ReaderRow> = stored,
): Promise<void> {
  if (session === undefined || deps.joinCut === undefined || rows.length === 0)
    return;
  const cut = await deps
    .joinCut(reader, session)
    .catch((): JoinCut => ({ from: Infinity, keep: new Set() }));
  if (!cut) return;
  const own = (row: ReaderRow): boolean =>
    rowAuthorOf(row, ownerId) === reader.userId;
  const keep = new Set(cut.keep);
  for (const row of rows) {
    const id = idOf(row._id);
    if (id === undefined) continue;
    if (sharedSince(stored.get(id) ?? row, reader, cut.from)) {
      keep.add(id);
      const question = idOf(row.inReplyTo);
      if (question !== undefined) keep.add(question);
    }
  }
  const absent = new Set<string>();
  for (const row of rows) {
    const id = idOf(row._id);
    const createdAt =
      timeOf(row.createdAt) ?? timeOf(stored.get(id ?? '')?.createdAt);
    if (
      id === undefined ||
      keep.has(id) ||
      own(row) ||
      addsReader(row, reader.userId) ||
      (createdAt !== undefined && createdAt >= cut.from)
    )
      continue;
    absent.add(id);
  }
  for (const row of rows) {
    const id = idOf(row._id);
    const turn = idOf(row.inReplyTo);
    if (
      id !== undefined &&
      turn !== undefined &&
      absent.has(turn) &&
      !keep.has(id) &&
      !own(row)
    )
      absent.add(id);
  }
  const validUntil = deps.now() + VERDICT_TTL_MS;
  for (const id of absent)
    out.set(id, {
      verdict: 'hidden',
      reason: 'sources',
      absent: true,
      validUntil,
    });
  const later = rows.filter((row) => {
    const id = idOf(row._id);
    return (
      id !== undefined &&
      isLabelledType(row) &&
      !absent.has(id) &&
      !keep.has(id) &&
      !own(row) &&
      out.get(id)?.verdict === 'visible'
    );
  });
  if (later.length === 0) return;
  const built = await builtBeforeCut(
    reader,
    deps,
    session,
    cut.from,
    later.map((row) => stored.get(idOf(row._id) ?? '') ?? row),
    known,
    // An answer is cleared by a share of the version followed: `keep` names it by id, from a share of its current one.
    (row, ver) =>
      own(row) ||
      (isLabelledType(row)
        ? sharedSince(row, reader, cut.from, ver)
        : keep.has(idOf(row._id) ?? '')),
  );
  if (built.size === 0) return;
  const hidden: RowVerdict = {
    verdict: 'hidden',
    reason: 'parent',
    validUntil,
  };
  const turns = turnsOf(rows);
  const runs = new Set<string>();
  const turnsHidden = new Set<number>();
  rows.forEach((row, i) => {
    if (!built.has(idOf(row._id) ?? '')) return;
    out.set(idOf(row._id) as string, hidden);
    const runId = runOf(row);
    if (runId !== undefined) runs.add(runId);
    turnsHidden.add(turns[i] ?? 0);
  });
  // A card goes with its run's answer, or with its turn's when it names no run.
  rows.forEach((row, i) => {
    const id = idOf(row._id);
    if (id === undefined || row.messageType !== 'tool_call' || own(row)) return;
    const runId = runOf(row);
    if (runId !== undefined ? runs.has(runId) : turnsHidden.has(turns[i] ?? 0))
      out.set(id, hidden);
  });
}

async function judgeRows(
  viewer: Reader,
  session: ReaderSession | undefined,
  rows: readonly ReaderRow[],
  opts: VisibleRowsOptions & Pick<JudgeOptions, 'forModel'>,
): Promise<Judged> {
  const deps = depsFor(viewer, { ...configured, ...opts.deps });
  const reader = asMember(viewer, session, opts.member);
  const now = deps.now();
  // A failed read of the rule leaves the stricter one.
  if (!(await deps.labelRule(reader.orgId).catch(() => true))) {
    const judged = perRecordJudged(
      reader,
      rows,
      opts.ownerId ?? idOf(session?.userId),
      now,
    );
    await markAbsent(
      reader,
      deps,
      rows,
      new Map(),
      judged.verdicts,
      opts.ownerId ?? idOf(session?.userId),
      opts.usableAgents,
    );
    await markBeforeJoin(
      reader,
      deps,
      session,
      rows,
      new Map(),
      judged.verdicts,
      opts.ownerId ?? idOf(session?.userId),
    );
    return judged;
  }
  const out = new Map<string, RowVerdict>();
  const forever = now + VERDICT_TTL_MS;
  const fresh = new Set(
    (opts.freshIds ?? [])
      .map((id) => idOf(id))
      .filter((id): id is string => id !== undefined),
  );
  const passed = rows.filter(
    (r) => idOf(r._id) !== undefined && isLabelledType(r),
  );
  const passedCopies = rows.filter(
    (r) => idOf(r._id) !== undefined && isCopy(r) && r.removedAt == null,
  );
  // Stored verdicts first, under what the check depends on beside its rows, read before anything else. Rows with no
  // answer among them need neither, and the reader that stands for every member is no one's to store a verdict for.
  const digest =
    opts.fresh === true || passed.length === 0 || reader.everyMember === true
      ? undefined
      : await checkDigestFor(deps, reader, session, passed, opts);
  // Every input of a verdict, and of the key it is stored under, is the stored one.
  const stores =
    opts.labelsLoaded === true
      ? [...passed, ...passedCopies]
      : await storedLabelsOf(deps, reader.orgId, [...passed, ...passedCopies]);
  const given = stores.slice(0, passed.length);
  // A copy that counts on earlier shares is shown while they hold: what it names is read with the answers.
  const copies = new Map<string, ReaderRow>();
  for (const copy of stores.slice(passed.length))
    copies.set(idOf(copy._id) as string, copy);
  const counting = [...copies.values()].filter(
    (copy) => copyCountedOn(copy)?.length !== 0,
  );
  // The answers the rows' cards follow, judged with the rows when the rows do not hold them.
  const cards = await cardContextOf(deps, reader.orgId, session, rows, given);
  const labelled =
    cards.answers.length === 0 ? given : [...given, ...cards.answers];
  // Who reads answers from before labels as they always did depends on when the rules started; a failed read of it
  // leaves only the owner and undated share rows as such readers.
  const switchAt =
    labelled.some((r) => versionOf(r) === LEGACY_LABEL_VER) ||
    rows.some(
      (r) =>
        idOf(r._id) === undefined &&
        isLabelledType(r) &&
        versionOf(r) === LEGACY_LABEL_VER,
    )
      ? await deps.switchAt(reader.orgId).catch(() => 0)
      : undefined;
  // A failed read of it keeps the stricter rule.
  const perRecordOthers = !(await deps
    .strictLabels(reader.orgId)
    .catch(() => true));
  const judge = new Judge(reader, deps, {
    switchAt,
    perRecordOthers,
    appConfig: opts.appConfig,
    usableAgents: opts.usableAgents,
    session,
    ownerId: opts.ownerId,
    timeoutMs: opts.timeoutMs,
    known: opts.known,
    extraIds: opts.extraIds,
    labelsLoaded: true,
    chatsRead: opts.chatsRead,
    forModel: opts.forModel,
  });
  const keyOf = (row: ReaderRow): string | undefined =>
    digest === undefined || fresh.has(idOf(row._id) as string)
      ? undefined
      : verdictKey({
          orgId: reader.orgId,
          viewerId: reader.userId,
          rowId: idOf(row._id) as string,
          labelVer: versionOf(row),
          epochDigest: epochDigestOf([
            digest,
            switchAt ?? null,
            rowDigest(row, judge.askerOf(row)),
            // Kept to the end, so a verdict of the strict rule keeps its key.
            ...(perRecordOthers ? ['per_record_others'] : []),
          ]),
        });
  const stored =
    digest === undefined
      ? new Map<string, StoredVerdict>()
      : await deps.store
          .getMany(
            labelled.map(keyOf).filter((k): k is string => k !== undefined),
          )
          .catch(() => new Map<string, StoredVerdict>());
  // The reader's own answer, read in its own chat: a fork deciding what to copy (`chatsRead`) still goes by the label.
  // A verdict stored before such an answer was always theirs to read is judged again.
  const askersOwn = (row: ReaderRow): boolean =>
    opts.chatsRead === undefined && judge.askerOf(row) === reader.userId;
  const toJudge = labelled.filter((row) => {
    const key = keyOf(row);
    const hit = key === undefined ? undefined : stored.get(key);
    if (!hit || (hit.v !== 'visible' && askersOwn(row))) return true;
    out.set(idOf(row._id) as string, {
      verdict: hit.v,
      ...(hit.reason !== undefined && { reason: hit.reason as HiddenReason }),
      ...(isBasis(hit.basis) && { basis: hit.basis }),
      validUntil: hit.validUntil,
    });
    return false;
  });
  if (
    toJudge.length > 0 ||
    counting.length > 0 ||
    (opts.extraIds?.length ?? 0) > 0
  ) {
    await judge.prepare([...toJudge, ...counting]);
    const toStore: Array<[string, StoredVerdict]> = [];
    for (const given of toJudge) {
      const id = idOf(given._id) as string;
      const row = judge.rows.get(id) ?? given;
      let verdict = verdictOf(
        judge.judge(row, versionOf(row), true),
        judge.validUntil,
        now,
      );
      // No label hides an answer from its own asker, whatever it built on: they read it when it was written. It goes on
      // as the asker's (`basis: 'asker'`), through the per-record view, as before labels; a run's new answer whose
      // check could not settle stays as the label decided it (retrieval checked its access). Other readers, and a
      // share's checks, still go by the label.
      if (verdict.verdict !== 'visible' && askersOwn(row)) {
        verdict =
          fresh.has(id) && verdict.verdict === 'unchecked'
            ? { verdict: 'visible', validUntil: now + UNCHECKED_TTL_MS }
            : {
                verdict: 'visible',
                basis: 'asker',
                ...(verdict.reason === 'parent'
                  ? { askerOnly: true as const }
                  : verdict.verdict === 'hidden' && {
                      askerLost: true as const,
                    }),
                validUntil: now + UNCHECKED_TTL_MS,
              };
      }
      // An answer shared with the reader at the version it shows: its text, when they cannot see it whole.
      if (verdict.verdict === 'hidden' && judge.covered(row, versionOf(row))) {
        verdict = { verdict: 'consented', validUntil: verdict.validUntil };
      }
      if (verdict.verdict === 'visible' && verdict.basis === undefined) {
        const asker = judge.askerOf(row);
        verdict = {
          ...verdict,
          // Not by its label, so the per-record view still reads it (`unlabelledAnswers`).
          basis:
            perRecordOthers && asker !== reader.userId
              ? 'before_labels'
              : basisOf(row, asker, reader),
        };
      }
      out.set(id, verdict);
      const key = keyOf(given);
      if (key !== undefined) {
        toStore.push([
          key,
          {
            v: verdict.verdict,
            ...(verdict.reason !== undefined && { reason: verdict.reason }),
            ...(verdict.basis !== undefined && { basis: verdict.basis }),
            validUntil: verdict.validUntil,
          },
        ]);
      }
    }
    if (toStore.length > 0)
      await deps.store.putMany(toStore).catch(() => undefined);
  }
  // A row holds what its caller read, and was judged by the version stored now. An answer written anew in between, while
  // a page waited for its checks, would show its old words on the new one's sources: it counts as not checked, with its
  // cards, until the caller reads the new version. Its asker may read both.
  passed.forEach((row, i) => {
    const id = idOf(row._id) as string;
    const kept = given[i] ?? row;
    const verdict = out.get(id)?.verdict;
    if (
      (verdict === 'visible' || verdict === 'consented') &&
      versionOf(row) !== versionOf(kept) &&
      // A row that names no version is from before them, or its caller left it out: then its words tell, if it has any.
      ((typeof row.labelVer === 'string' && row.labelVer !== '') ||
        (row.content !== undefined && row.content !== kept.content)) &&
      !(askersOwn(row) && askersOwn(kept))
    )
      out.set(id, verdictOf('unchecked', judge.validUntil, now));
  });
  // Questions, notes and copies; cards by their run's answer, and a card's answer by its card.
  const turns = turnsOf(rows);
  const answerOfTurn = new Map<number, RowVerdict>();
  rows.forEach((row, i) => {
    const id = idOf(row._id);
    if (id === undefined || !isLabelledType(row)) return;
    const verdict = out.get(id);
    const turn = turns[i] ?? 0;
    const seen = answerOfTurn.get(turn);
    if (verdict && (!seen || seen.verdict === 'visible'))
      answerOfTurn.set(turn, verdict);
  });
  const answerOfRun = new Map<string, RowVerdict>();
  for (const row of labelled) {
    const runId = runOf(row);
    const verdict = out.get(idOf(row._id) ?? '');
    if (runId === undefined || !verdict) continue;
    const seen = answerOfRun.get(runId);
    if (!seen || seen.verdict === 'visible') answerOfRun.set(runId, verdict);
  }
  const rowsOwnerId = opts.ownerId ?? idOf(session?.userId);
  /**
   * A card goes with its run's answer: shown with it, hidden with it, and its asker's alone while no
   * answer of its run is read. A card stamped with no run goes with its turn's answer among the rows. A share shows an
   * answer's text alone, never its cards.
   */
  const cardVerdict = (
    card: ReaderRow,
    turnAnswer: RowVerdict | undefined,
  ): RowVerdict => {
    const runId = runOf(card);
    const answer = runId === undefined ? turnAnswer : answerOfRun.get(runId);
    if (answer) {
      if (answer.verdict === 'visible')
        return { verdict: 'visible', validUntil: answer.validUntil };
      return answer.verdict === 'consented'
        ? { verdict: 'hidden', reason: 'parent', validUntil: answer.validUntil }
        : answer;
    }
    return rowAuthorOf(card, rowsOwnerId) === reader.userId
      ? { verdict: 'visible', validUntil: forever }
      : { verdict: 'hidden', reason: 'sources', validUntil: forever };
  };
  rows.forEach((row, i) => {
    const id = idOf(row._id);
    if (id === undefined || isLabelledType(row)) return;
    const type = row.messageType;
    if (type === SHARED_ANSWER) {
      const copy = copies.get(id);
      out.set(
        id,
        copy !== undefined && judge.copyShows(copy)
          ? { verdict: 'consented', validUntil: forever }
          : {
              verdict: 'hidden',
              reason: 'parent',
              validUntil: forever,
              // A copy that shows the reader nothing is not theirs at all: not even a locked row. Its sharer keeps it.
              ...(rowAuthorOf(row, rowsOwnerId) !== reader.userId && {
                absent: true as const,
              }),
            },
      );
      return;
    }
    if (type === 'tool_call') {
      out.set(id, cardVerdict(row, answerOfTurn.get(turns[i] ?? 0)));
      return;
    }
    if (typeof type === 'string' && HUMAN.has(type)) {
      out.set(id, { verdict: 'visible', validUntil: forever });
      return;
    }
    // A kind of row this build does not know shows nothing.
    out.set(id, {
      verdict: 'hidden',
      reason: 'label_unknown_version',
      validUntil: forever,
    });
  });
  // A question that answers a card holds the card's words and what its author picked: anyone else reads only that the
  // card was answered, as the card reads to them when they may see it. The card is the one it was bound to; for one
  // stored before that was recorded, the card before it in its turn among the rows, else none.
  const cardBefore = (i: number): ReaderRow | undefined => {
    for (let j = i - 1; j >= 0; j -= 1) {
      if ((turns[j] ?? 0) !== (turns[i] ?? 0)) return undefined;
      if (rows[j]?.messageType === 'tool_call') return rows[j];
    }
    return undefined;
  };
  rows.forEach((row, i) => {
    const id = idOf(row._id);
    const named = answeredCardOf(row);
    const approval = isApprovalAnswer(row);
    if (
      id === undefined ||
      (named === undefined && !approval && !isUnboundCardAnswer(row))
    )
      return;
    if (rowAuthorOf(row, rowsOwnerId) === reader.userId) return;
    // An approval's answer holds no word of its card, only the decision, which nobody else is given: it follows no card.
    if (approval) {
      out.set(id, {
        verdict: 'visible',
        cardWithheld: true,
        validUntil: forever,
      });
      return;
    }
    const card = named !== undefined ? cards.cards.get(named) : cardBefore(i);
    const cardId = card === undefined ? undefined : idOf(card._id);
    const shown =
      card === undefined
        ? undefined
        : ((cardId !== undefined ? out.get(cardId) : undefined) ??
          cardVerdict(card, undefined));
    out.set(id, {
      verdict: 'visible',
      cardWithheld: true,
      validUntil: shown?.validUntil ?? forever,
    });
  });
  // Last: a row kept to an agent's users is no one else's, whatever its label says, and nor is a row from before the
  // reader's view of the chat starts. Its fields as stored, for the rows whose stored fields were read.
  const storedRows = new Map(
    [...given, ...copies.values()].map((row) => [
      idOf(row._id) as string,
      judge.rows.get(idOf(row._id) as string) ?? row,
    ]),
  );
  await markAbsent(
    reader,
    deps,
    rows,
    storedRows,
    out,
    rowsOwnerId,
    opts.usableAgents,
    judge,
  );
  await markBeforeJoin(
    reader,
    deps,
    session,
    rows,
    storedRows,
    out,
    rowsOwnerId,
    judge.rows,
  );
  return {
    verdicts: out,
    rows: judge.rows,
    stored: storedRows,
    judge,
    ...(switchAt !== undefined && { switchAt }),
  };
}

const isBasis = (value: unknown): value is RowVerdict['basis'] =>
  value === 'label' || value === 'asker' || value === 'before_labels';

/** What a shown answer was shown by: its label when it could be relied on, else being the asker's or older. */
const basisOf = (
  row: ReaderRow,
  asker: string | undefined,
  reader: Reader,
): NonNullable<RowVerdict['basis']> => {
  if (labelStateOf(row) === 'ok') return 'label';
  return asker !== undefined && asker === reader.userId
    ? 'asker'
    : 'before_labels';
};

/**
 * Marks in `verdicts` each answer of `agentLost` (`agentReadsCheck`) with its own marker, and its turn's cards with the
 * turn's: one that is lost says more than one that could not be checked. A run's new answer that could not be checked
 * says nothing by itself, and goes with its turn too.
 */
const hideAgentLost = (
  rows: ReadonlyArray<ReaderRow & Plain>,
  agentLost: ReadonlyMap<object, object>,
  verdicts: Map<string, RowVerdict>,
  freshIds: VisibleRowsOptions['freshIds'],
): void => {
  if (agentLost.size === 0) return;
  const turns = turnsOf(rows);
  const fresh = new Set(freshIds?.map(String));
  const ownMarker = (row: ReaderRow & Plain): object | undefined => {
    const marker = agentLost.get(row);
    return marker === ANSWER_UNCONFIRMED && fresh.has(idOf(row._id) ?? '')
      ? undefined
      : marker;
  };
  const byTurn = new Map<number, object>();
  rows.forEach((row, i) => {
    const marker = ownMarker(row);
    const turn = turns[i] ?? 0;
    if (
      marker !== undefined &&
      idOf(row._id) !== undefined &&
      (marker !== ANSWER_UNCONFIRMED || !byTurn.has(turn))
    )
      byTurn.set(turn, marker);
  });
  rows.forEach((row, i) => {
    const marker = ownMarker(row) ?? byTurn.get(turns[i] ?? 0);
    const id = idOf(row._id);
    const verdict = id === undefined ? undefined : verdicts.get(id);
    if (
      marker !== undefined &&
      id !== undefined &&
      verdict !== undefined &&
      verdict.verdict !== 'hidden' &&
      (agentLost.has(row) || row.messageType === 'tool_call')
    )
      verdicts.set(id, {
        ...perRecordVerdict({ ...marker }),
        ...(verdict.verdict === 'visible' && {
          agentLost: true as const,
          ...(verdict.basis !== undefined && { basis: verdict.basis }),
        }),
      });
  });
};

/**
 * `judgeRows`, and of each answer it shows, whether the service agent can still open what it read (`agentReadsCheck`):
 * its label says nothing of that. `readerView` asks it itself, beside the per-record view.
 */
async function judgeWithAgentReads(
  viewer: Reader,
  session: ReaderSession | undefined,
  rows: readonly ReaderRow[],
  opts: VisibleRowsOptions,
): Promise<Map<string, RowVerdict>> {
  // One access request answers both checks.
  const known =
    viewer.everyMember === true
      ? askingNothing(opts.known?.deadline)
      : (opts.known ?? newReadable());
  known.deadline ??= Date.now() + (opts.timeoutMs ?? DEFAULT_CHECK_TIMEOUT_MS);
  const judged = await judgeRows(viewer, session, rows, { ...opts, known });
  const { verdicts } = judged;
  const ownerId = opts.ownerId ?? idOf(session?.userId);
  const storedOf = (
    row: ReaderRow,
    stored: ReadonlyMap<string, ReaderRow> | undefined,
  ): ReaderRow & Plain => ({ ...stored?.get(idOf(row._id) ?? ''), ...row });
  let asRows = rows.map((row) => storedOf(row, judged.stored));
  const isShown = (row: ReaderRow): boolean => {
    const verdict = verdicts.get(idOf(row._id) ?? '')?.verdict;
    return verdict === 'visible' || verdict === 'consented';
  };
  // Only an answer read anything.
  const answers = asRows.filter((row) => isLabelledType(row) && isShown(row));
  if (answers.length === 0) return verdicts;
  // A row may be passed with no word of what its run read: its stored label fields say it.
  const unsaid = answers.filter(
    (row) => !('sourcesRead' in row) && !('sourcesGiven' in row),
  );
  const unread = new Set<string>();
  if (unsaid.length > 0) {
    const ids = unsaid.map((row) => idOf(row._id) as string);
    try {
      const deps = { ...configured, ...opts.deps };
      const stored = await deps.labels(viewer.orgId, ids);
      asRows = asRows.map((row) => storedOf(row, stored));
    } catch {
      for (const id of ids) unread.add(id);
    }
  }
  // A search reads answers of many chats: each is judged as its own chat's.
  const elsewhere = new Map<ReaderRow, string>();
  for (const row of asRows) {
    const chatId = idOf(row.sessionId);
    if (
      chatId !== undefined &&
      chatId !== idOf(session?._id) &&
      isLabelledType(row) &&
      isShown(row) &&
      needsChatAgent(row as unknown as ViewerMessage)
    )
      elsewhere.set(row, chatId);
  }
  let chats: ReadonlyMap<string, ReaderSession> = new Map();
  if (elsewhere.size > 0)
    try {
      chats = await { ...configured, ...opts.deps }.chats(viewer.orgId, [
        ...new Set(elsewhere.values()),
      ]);
    } catch {
      // Whose chat it is can't be told now: such an answer waits.
    }
  for (const [row, chatId] of elsewhere)
    if (!chats.has(chatId)) unread.add(idOf(row._id) ?? '');
  const agentChatOf = (
    chat: ReaderSession | undefined,
  ): { agentChat: boolean; agentKey?: string } => {
    const agentKey = idOf(chat?.agentKey);
    return {
      agentChat: agentKey !== undefined || idOf(chat?.projectId) !== undefined,
      ...(agentKey !== undefined && { agentKey }),
    };
  };
  const checked = await agentReadsCheck(
    (opts.appConfig ?? appConfigOf?.()) as AppConfig,
    viewer,
    asRows.filter(
      (row) => row.messageType === 'user_query' || isShown(row),
    ) as unknown as ViewerMessage[],
    (m) => rowAuthorOf(m, turnOwnerOf(m, ownerId)),
    {
      ...agentChatOf(session),
      chatOfRow: (m) => {
        const chatId = elsewhere.get(m as unknown as ReaderRow);
        return chatId === undefined
          ? undefined
          : agentChatOf(chats.get(chatId));
      },
      known,
      timeoutMs: opts.timeoutMs,
      sessionId: idOf(session?._id),
    },
  );
  const agentLost = new Map<object, object>(checked);
  for (const row of asRows)
    if (unread.has(idOf(row._id) ?? '')) agentLost.set(row, ANSWER_UNCONFIRMED);
  hideAgentLost(asRows, agentLost, verdicts, opts.freshIds);
  return verdicts;
}

/**
 * Each row's verdict for `viewer`, by row id. A question, note or system line is visible; an answer or error is
 * judged by its label; a card follows its turn's answer and is its asker's own; a shared copy is shown to members
 * as text. An answer that rests on what a service agent read as itself is hidden once the agent can't open it. Every
 * failed check hides.
 */
export async function visibleRows(
  viewer: Reader,
  session: ReaderSession | undefined,
  rows: readonly ReaderRow[],
  opts: VisibleRowsOptions = {},
): Promise<Map<string, RowVerdict>> {
  return judgeWithAgentReads(viewer, session, rows, opts);
}

/**
 * Each of `readers`' verdict of `row`, in their order, as `visibleRows` gives it to each of them alone: what a notice
 * of the row asks, to tell only the people it may be shown to. What is the same whoever reads (the row's stored label
 * and closure, the shares of its chats, the chats and runs it names) is read once for all of them (`readOnce`); each
 * reader then gets their own judgement and access request, `PEOPLE_AT_ONCE` at a time, as `Judge.openFor` checks the
 * people a share names. Undefined for a row with no id.
 */
export async function visibleToEach(
  readers: readonly Reader[],
  session: ReaderSession | undefined,
  row: ReaderRow,
  opts: VisibleRowsOptions = {},
): Promise<Array<RowVerdict | undefined>> {
  const id = idOf(row._id);
  if (id === undefined) return readers.map(() => undefined);
  const deps = readOnce({ ...configured, ...opts.deps });
  return eachAtMost(readers, PEOPLE_AT_ONCE, async (reader) =>
    (
      await judgeWithAgentReads(reader, session, [row], {
        ...opts,
        deps,
        // What one reader can open says nothing of the next.
        known: undefined,
      })
    ).get(id),
  );
}

/**
 * `deps` for one check of many readers: every read that is the same whoever reads is made once for the same
 * arguments, among them the stored rows and runs, the chats and their audience epochs, the rule, the switch, and the
 * closure store's closures and shares. The access request, the agent, chat and project checks, the per-record view
 * (and the rows it is given), the epochs and the stored verdicts stay each reader's own.
 */
const readOnce = (deps: VisibilityDeps): VisibilityDeps => {
  const store = deps.closures;
  return {
    ...deps,
    labels: onceEach((orgId: string, ids: readonly string[]) =>
      deps.labels(orgId, ids),
    ),
    runs: onceEach(
      (
        orgId: string,
        sessionIds: readonly string[],
        runIds: readonly string[],
      ) => deps.runs(orgId, sessionIds, runIds),
    ),
    chats: onceEach((orgId: string, ids: readonly string[]) =>
      deps.chats(orgId, ids),
    ),
    audiences: onceEach((orgId: string, chatIds: readonly string[]) =>
      deps.audiences(orgId, chatIds),
    ),
    labelRule: onceEach((orgId: string) => deps.labelRule(orgId)),
    strictLabels: onceEach((orgId: string) => deps.strictLabels(orgId)),
    switchAt: onceEach((orgId: string) => deps.switchAt(orgId)),
    ...(store && {
      closures: {
        get: onceEach((orgId: string, keys: readonly string[]) =>
          store.get(orgId, keys),
        ),
        put: (orgId, closures) => store.put(orgId, closures),
        shares: onceEach((orgId: string, sessionIds: readonly string[]) =>
          store.shares(orgId, sessionIds),
        ),
      },
    }),
  };
};

/** `read` once for each list of arguments: callers with the same ones, at the same time or later, share its answer. */
const onceEach = <A extends unknown[], R>(
  read: (...args: A) => Promise<R>,
): ((...args: A) => Promise<R>) => {
  const made = new Map<string, Promise<R>>();
  return (...args: A): Promise<R> => {
    const key = JSON.stringify(args);
    const known = made.get(key);
    if (known) return known;
    const pending = read(...args);
    made.set(key, pending);
    return pending;
  };
};

/** Whether `viewer` may read `ver` of `row` whole, now (no stored verdict is used). */
export async function fullOK(
  viewer: Reader,
  row: ReaderRow,
  ver: string,
  opts: {
    session?: ReaderSession;
    deps?: Partial<VisibilityDeps>;
    timeoutMs?: number;
  } = {},
): Promise<boolean> {
  const deps: VisibilityDeps = { ...configured, ...opts.deps };
  const reader = asMember(viewer, opts.session, undefined);
  const judge = new Judge(reader, deps, {
    session: opts.session,
    timeoutMs: opts.timeoutMs,
  });
  const own = ver === versionOf(row);
  const id = idOf(row._id);
  await judge.prepare([row], id === undefined ? [] : [{ id, ver }]);
  const loaded = judge.rows.get(id ?? '') ?? row;
  return judge.judge(loaded, ver, own) === 'pass';
}

// ---- sharing ----------------------------------------------------------------------------------------------

/**
 * Whether the share of `ver` of `row` (a row with its label fields) covers `viewer` now, read in `session`: its consent
 * in this chat, the viewer's membership, the agents it stays with and the shares it counts on. An agent is asked on the
 * viewer's behalf unless they carry an identity of their own.
 */
export function shareCovers(
  viewer: Reader,
  row: ReaderRow,
  ver: string,
  opts: { session: ReaderSession; deps?: Partial<VisibilityDeps> },
): Promise<boolean> {
  const { session } = opts;
  const reader = asMember(
    { ...viewer, identity: viewer.identity ?? ON_BEHALF_OF_READER },
    session,
    true,
  );
  const deps = depsFor(reader, { ...configured, ...opts.deps });
  return new Judge(reader, deps, {
    session,
    labelsLoaded: true,
  }).coveredAlone(row, ver);
}

/**
 * Who a share reaches: everyone in the chat, the people of it `userIds` names, or people outside the chat (a file
 * grant): those `outside` names, or, as `'outside'`, people nobody named.
 */
export type WidenAudience =
  | 'everyone'
  | { userIds: string[] }
  | 'outside'
  | { outside: readonly string[] };

/** The people a grant outside the chat names: undefined for one that names nobody, and for a share in the chat. */
const grantedTo = (audience: WidenAudience): readonly string[] | undefined =>
  typeof audience === 'object' && 'outside' in audience
    ? audience.outside
    : undefined;

export interface WidenResult {
  ok: boolean;
  code?:
    | 'SHARE_NOT_WIDENABLE'
    | 'SHARE_NOT_ALLOWED_AGENT'
    /** It holds a result read with a sign-in an administrator shares. */
    | 'SHARE_NOT_ALLOWED_SIGN_IN';
  /** Agents the share must stay with (`AnswerConsent.agents`); absent for none. */
  limitedTo?: string[];
  /** Of `limitedTo`, the service agents whose own account the work behind it read or acted on; absent for none. */
  serviceWork?: string[];
  /** The earlier shares it would count on (`AnswerConsent.on`); absent for none. */
  on?: Array<{ row: string; ver: string }>;
  /** Of the people a share names, those who cannot open what the answer used. */
  cannotOpen?: string[];
}

/**
 * Whether the asker of `row` may widen `ver` of it to `audience`, sharing it in `session`: the chat it is read in, or for
 * a thread's row the thread's read session (its room's people, its own id, its room's id). Every row in what it built
 * on must have a label this build can rely on, and the asker must be able to open everything every one of them used by
 * their own access, or count on someone's share of it. A share inside the chat may count on an earlier share in this
 * same chat (a thread's: in the thread, or in its room) that already reaches everyone this one would (`reachesIn`):
 * shared with everyone there, every member now and later but whom it was stopped for; shared with people, each of them
 * by their membership now; a copy, everyone there but whom it was stopped for. A share with people never stands for one
 * with everyone, since people added later are not named in it. `on` names the shares it counts on. An agent stops no
 * share in the chat while its own record says it is no service account and the asker can use it; text it gave them of a
 * skill they can't open keeps the share with people who can use it (`limitedTo`). A label too old to say whether it
 * gave any is taken to say so while the agent has such a skill now, or that can't be read. What a service agent's own
 * account read or did, as its label's `service` entry says, keeps the share with the people who can use that agent
 * too; its work no label says is its (from before labels), and a sign-in an administrator shares, is never shared.
 * Outside the chat (a file grant) no share of any kind counts, and an agent's work goes only to people who can use the
 * agent, or from its owner to anyone when its run was given no text of a skill they can't open (`walkOutside`). A person's message an answer replied to carries no label:
 * in the chat, a question or a note of the room the share reaches (`roomSharedIn`) that every reader of it reads
 * (`readByTheRoom`) asks nothing more, and is no earlier share counted on; any other (one taken out, a thread's, one
 * that answers a card), or one outside it, stops the share.
 */
export async function widenOK(
  row: ReaderRow,
  ver: string,
  audience: WidenAudience,
  opts: { session?: ReaderSession; deps?: Partial<VisibilityDeps> } = {},
): Promise<WidenResult> {
  const deps: VisibilityDeps = { ...configured, ...opts.deps };
  const { session } = opts;
  const sharer = idOf(row.requestedBy);
  const orgId = idOf(row.orgId) ?? idOf(session?.orgId);
  if (sharer === undefined || orgId === undefined) return NOT_WIDENABLE;
  const scope =
    audience === 'outside' || grantedTo(audience) !== undefined
      ? 'outside'
      : 'chat';
  // In the chat, the sharer shares what they read as its member now. Outside it they are no member of anything; what
  // they may use is asked on their behalf either way.
  const reader: Reader =
    scope === 'outside'
      ? { userId: sharer, orgId, identity: ON_BEHALF_OF_READER }
      : {
          ...asMember({ userId: sharer, orgId }, session, true),
          member: true,
          identity: ON_BEHALF_OF_READER,
        };
  const id = idOf(row._id);
  const judge = new Judge(reader, deps, {
    session,
    timeoutMs: DEFAULT_CHECK_TIMEOUT_MS,
  });
  const closures = await judge.prepareClosures(
    [row],
    id === undefined ? [] : [{ id, ver }],
  );
  const start = judge.rows.get(id ?? '') ?? row;
  const here = chatsSharedIn(start, session);
  if (!here) return NOT_WIDENABLE;
  const room = scope === 'chat' ? roomSharedIn(session) : undefined;
  // An agent behind the row or its chat is asked about by its own record, whatever the label says.
  const agentKeys = [
    idOf(start.respondingAgentKey),
    idOf(session?.agentKey),
  ].filter((k): k is string => k !== undefined);
  let decided: WidenResult | undefined | 'walk' = 'walk';
  if (
    closures &&
    agentKeys.length === 0 &&
    (scope === 'outside' ||
      (session?.agentRoomId == null && !judge.needsWalk(start, ver)))
  ) {
    await judge.settleClosures();
    decided = judge.widenByClosures(start, ver, scope, room);
  }
  let decider = judge;
  if (decided === 'walk') {
    // Only the labels say: the walk reads every version behind the answer, up to a budget.
    decider = new Judge(reader, deps, {
      session,
      timeoutMs: DEFAULT_CHECK_TIMEOUT_MS,
      treeRowsMax: WIDEN_TREE_ROWS_MAX,
      sharing: agentKeys,
    });
    await decider.prepareTree([row]);
    const top = decider.rows.get(id ?? '') ?? row;
    decided =
      scope === 'outside'
        ? await walkOutside(
            decider,
            deps,
            top,
            ver,
            agentKeys,
            grantedTo(audience),
          )
        : await walkInChat(
            decider,
            deps,
            top,
            ver,
            here,
            room,
            agentKeys,
            session,
            chatAudienceOf(audience),
          );
  }
  if (decided?.ok === false) return decided;
  const result: WidenResult = decided ?? { ok: true };
  if (typeof audience === 'object' && 'userIds' in audience) {
    const opens = await decider.openFor(
      audience.userIds.map((userId) => ({
        userId,
        orgId,
        member: true,
        memberSince: session ? memberSinceOf(session, userId) : undefined,
      })),
      start,
      ver,
    );
    const cannot = audience.userIds.filter((_, i) => !opens[i]);
    if (cannot.length > 0) result.cannotOpen = cannot;
  }
  return result;
}

/** Why a share `widenOK` refused as not widenable can't be made (`whyNotWidenable`). */
export interface WidenReason {
  ok: false;
  code:
    | 'SHARE_NOT_WIDENABLE'
    | 'SHARE_BUILT_ON_SHARED'
    | 'SHARE_UNLABELLED'
    | 'SHARE_STOPPED_UNCHECKED'
    | 'SHARE_NOT_CHECKED';
  /** SHARE_BUILT_ON_SHARED: who asked the answer shared with the sharer, whose name the sharer sees on it. */
  by?: string;
}

const NOT_CHECKED: WidenReason = { ok: false, code: 'SHARE_NOT_CHECKED' };
const UNLABELLED: WidenReason = { ok: false, code: 'SHARE_UNLABELLED' };
const STOPPED_UNCHECKED: WidenReason = {
  ok: false,
  code: 'SHARE_STOPPED_UNCHECKED',
};
const CANNOT_OPEN: WidenReason = { ok: false, code: 'SHARE_NOT_WIDENABLE' };

/**
 * Why `widenOK` refused a share in its chat with `audience` (everyone, by default) as not widenable, told to its asker
 * alone: the first version behind the answer, nearest first, that the asker can't pass. One they read only through
 * someone else's share (shared with them in place, or a copy someone else put in the chat) that doesn't reach everyone
 * this share would (SHARE_BUILT_ON_SHARED, `by` its asker, whose name they see on it), an answer with no label or one
 * this build can't read (SHARE_UNLABELLED), one whose label was not completed (SHARE_NOT_CHECKED), or something they
 * can't open or use now (SHARE_NOT_WIDENABLE). What is behind an earlier share that does reach them is the sharer's only
 * through it, so it is never the reason for what they can open, only for a label not to be relied on, which refuses at
 * any depth. The answer itself stopped before its label came is SHARE_STOPPED_UNCHECKED, not one made before the
 * checks. A question or a note behind it is none of these: one every reader of the room reads stops no share, and any
 * other (one taken out, a thread's, one that answers a card) has no reason of its own to tell. It is asked only after
 * the refusal and never makes a share: what it can't tell is SHARE_NOT_CHECKED. With `othersOnly`, it asks only whether
 * the answer is built on someone else's answer the asker can't pass by their own access, at any depth: they had it
 * through a share, held now or stopped since (SHARE_BUILT_ON_SHARED), so even its text may not go further; any other
 * reason reads as SHARE_NOT_CHECKED.
 */
export async function whyNotWidenable(
  row: ReaderRow,
  ver: string,
  opts: {
    session?: ReaderSession;
    deps?: Partial<VisibilityDeps>;
    audience?: WidenAudience;
    othersOnly?: boolean;
  } = {},
): Promise<WidenReason> {
  const deps: VisibilityDeps = { ...configured, ...opts.deps };
  const { session, othersOnly = false } = opts;
  const sharer = idOf(row.requestedBy);
  const orgId = idOf(row.orgId) ?? idOf(session?.orgId);
  // The previous release wrote no asker on an answer, so an answer without one was made before the checks.
  if (sharer === undefined) return UNLABELLED;
  if (orgId === undefined) return NOT_CHECKED;
  // Stopped before its label came: what it was made from was never recorded, so nothing behind it can say more.
  if (ver === versionOf(row) && stoppedBeforeLabel(row))
    return STOPPED_UNCHECKED;
  const reader: Reader = {
    ...asMember({ userId: sharer, orgId }, session, true),
    member: true,
    identity: ON_BEHALF_OF_READER,
  };
  const agentKeys = [
    idOf(row.respondingAgentKey),
    idOf(session?.agentKey),
  ].filter((k): k is string => k !== undefined);
  const judge = new Judge(reader, deps, {
    session,
    timeoutMs: DEFAULT_CHECK_TIMEOUT_MS,
    treeRowsMax: WIDEN_TREE_ROWS_MAX,
    sharing: agentKeys,
  });
  try {
    await judge.prepareTree([row]);
  } catch {
    return NOT_CHECKED;
  }
  const start = judge.rows.get(idOf(row._id) ?? '') ?? row;
  const reaches = reachesIn(
    judge,
    chatsSharedIn(start, session) ?? new Set<string>(),
    chatAudienceOf(opts.audience ?? 'everyone'),
    session,
  );
  const theirs = passedBySharer(judge, start, ver, reaches);
  let first = true;
  for (const { row: behind, ver: at, own, via } of versionsBehind(
    judge,
    start,
    ver,
  ).versions.values()) {
    const mine = theirs.has(closureKey(idOf(behind._id) ?? '', at));
    const outcome = judge.directOf(behind, at, own);
    const { state, short } = versionAt(behind, at, own);
    // Read only through someone else's share: shared with them where it is, or a copy whose thread they don't read.
    const sharedWithThem =
      !first &&
      (via !== undefined
        ? !judge.readsOriginalOf(via)
        : consentAt(behind, at) !== undefined &&
          consentCovers(behind, at, reader));
    // Someone else's answer they can't open themselves reached them only through a share, held now or stopped since.
    // One that names no asker (the previous release wrote none) is its chat owner's, as the chat read says.
    const askedBy = judge.askerOf(behind);
    const someoneElses =
      othersOnly && !first && isLabelledType(behind) && askedBy !== sharer;
    first = false;
    if (mine && outcome !== 'pass' && (sharedWithThem || someoneElses)) {
      const by = askedBy;
      return {
        ok: false,
        code: 'SHARE_BUILT_ON_SHARED',
        ...(by !== undefined && { by }),
      };
    }
    if (othersOnly) continue;
    // A question or a note never carries a label (it is a person's words): it is no answer from before the checks, and
    // the asker can read it. The share passes one that every reader of the room reads; with any other in the way and
    // nothing else, the reason is what this can't tell (below).
    if (!isLabelledType(behind)) continue;
    if (
      state === 'missing' ||
      state === 'legacy' ||
      state === 'unknown_version'
    )
      return UNLABELLED;
    if (state !== 'ok' || short || (mine && outcome === 'unchecked'))
      return NOT_CHECKED;
    if (mine && outcome !== 'pass') return CANNOT_OPEN;
  }
  if (agentKeys.some((key) => !judge.mayUse(key))) return CANNOT_OPEN;
  return NOT_CHECKED;
}

/**
 * The versions behind `ver` of `start`, itself first, that its sharer must pass by their own access: those reached from
 * it through no earlier share or copy that `reaches` everyone the share would. One that does stands for everything
 * behind it, as the walk counts on it there (`walkInChat`).
 */
function passedBySharer(
  judge: Judge,
  start: ReaderRow,
  ver: string,
  reaches: (row: ReaderRow, at: string) => boolean,
): ReadonlySet<string> {
  const out = new Set<string>();
  const todo: Array<{ row: ReaderRow; ver: string; own: boolean }> = [
    { row: start, ver, own: ver === versionOf(start) },
  ];
  for (let next = todo.shift(); next !== undefined; next = todo.shift()) {
    const { row, ver: at, own } = next;
    const key = closureKey(idOf(row._id) ?? '', at);
    if (out.has(key)) continue;
    out.add(key);
    for (const parent of listOf<LabelParent>(
      versionAt(row, at, own).label?.parents,
    )) {
      if (!isPlain(parent) || typeof parent.id !== 'string') continue;
      const p = judge.rows.get(parent.id);
      if (parent.id !== '' && p !== undefined && reaches(p, parent.ver))
        continue;
      const refs =
        parent.id === ''
          ? judge.wroteFilesOf(writingRunOf(parent) ?? '')
          : [isCopy(p) ? originalOf(p) : parent];
      for (const ref of refs) {
        const behind = ref && judge.rows.get(ref.id);
        if (behind && !isCopy(behind) && typeof ref.ver === 'string')
          todo.push({ row: behind, ver: ref.ver, own: false });
      }
    }
  }
  return out;
}

/**
 * The chats a share of `row` in `session` is made in: the row's own, and for a thread's row its room. Undefined when the
 * session is not the row's: what it says of the people there is not about the row.
 */
const chatsSharedIn = (
  row: ReaderRow,
  session: ReaderSession | undefined,
): ReadonlySet<string> | undefined => {
  const own = idOf(row.sessionId);
  const read = idOf(session?._id);
  if (read === undefined) return new Set(own === undefined ? [] : [own]);
  if (own !== undefined && own !== read) return undefined;
  return new Set(
    [read, idOf(session?.parentId), idOf(session?.agentRoomId)].filter(
      (chat): chat is string => chat !== undefined,
    ),
  );
};

/**
 * The chat a share of a row read in `session` puts the answer before, whoever reads there: the chat itself, or for a
 * thread's row its room. A private thread's answer is shared as a copy in its room; an agent thread's share with
 * everyone puts a message there too, and one with people names people of the room. None without a session.
 */
const roomSharedIn = (
  session: ReaderSession | undefined,
): string | undefined =>
  session === undefined
    ? undefined
    : (idOf(session.agentRoomId) ??
      idOf(session.parentId) ??
      idOf(session._id));

const NOT_WIDENABLE: WidenResult = { ok: false, code: 'SHARE_NOT_WIDENABLE' };
const AGENT_CONTENT: WidenResult = {
  ok: false,
  code: 'SHARE_NOT_ALLOWED_AGENT',
};
const SIGN_IN_CONTENT: WidenResult = {
  ok: false,
  code: 'SHARE_NOT_ALLOWED_SIGN_IN',
};

/**
 * The first `tagset` whose labels say whether an agent's run was given skill text its asker can't open (`skill`, the AI
 * backend's `TAGSET`). For an agent's answer labelled before, or not at all, its agents' records say it
 * (`hasClosedSkill`).
 */
const SKILLS_SAID_SINCE = 2;

/** Rows the share check's walk may read when the closures cannot decide it; past it, the share is refused. */
const WIDEN_TREE_ROWS_MAX = 5_000;

/**
 * The walk of every version behind `start` for a grant outside its chat (a file shown to `grantees`, or to people nobody
 * named), read by `judge`'s tree (`prepareTree`): the first refusal met, else undefined. No share of any kind counts:
 * the granter must open every version by their own access, and a file a run read is the version of the answer whose
 * run wrote it. What a service agent did, or a sign-in an administrator shares, never goes out. Every other agent
 * behind it, its asker must still be able to use, by its record no service agent; its work goes only to people who can
 * use it, as a share in the chat that stays with it does, except from its owner, who chose who uses it,
 * when its run was given no text of a skill they can't open.
 */
async function walkOutside(
  judge: Judge,
  deps: VisibilityDeps,
  start: ReaderRow,
  ver: string,
  /** The agents of the row and of the chat it is read in. */
  agentKeys: readonly string[],
  grantees: readonly string[] | undefined,
): Promise<WidenResult | undefined> {
  const agents = new Set<string>(agentKeys);
  /** Agents whose runs, by their labels, were given text of a skill their asker can't open. */
  const skilled = new Set<string>();
  /** Agents of versions whose labels are too old to say so: the agent's record says it now. */
  const unsaid = new Set<string>();
  // The versions on the path being walked, and what each finished one gave: a version reached again by another path
  // (an answer and a later one both built on it) is judged once; one met again on its own path is a loop.
  const visiting = new Set<string>();
  const finished = new Map<string, WidenResult | undefined>();
  const walk = (
    current: ReaderRow,
    at: string,
    own: boolean,
  ): WidenResult | undefined => {
    const key = `${idOf(current._id) ?? ''}@${at}`;
    if (finished.has(key)) return finished.get(key);
    if (visiting.has(key)) return NOT_WIDENABLE;
    visiting.add(key);
    const result = walkOnce(current, at, own);
    visiting.delete(key);
    finished.set(key, result);
    return result;
  };
  const walkOnce = (
    current: ReaderRow,
    at: string,
    own: boolean,
  ): WidenResult | undefined => {
    const { label, state } = versionAt(current, at, own);
    if (state !== 'ok' || !label) return NOT_WIDENABLE;
    const direct: Plain = isPlain(label.direct) ? label.direct : {};
    if (listOf(direct.saVrids).length > 0) return AGENT_CONTENT;
    const quiet = label.tagset < SKILLS_SAID_SINCE;
    if (quiet) for (const key of agentKeys) unsaid.add(key);
    for (const agent of listOf<unknown>(direct.agents)) {
      const key = isPlain(agent) ? idOf(agent.key) : undefined;
      if (!isPlain(agent) || key === undefined || agent.kind !== 'config')
        return AGENT_CONTENT;
      agents.add(key);
      if (agent.skill === true) skilled.add(key);
      if (quiet) unsaid.add(key);
    }
    const responder = idOf(current.respondingAgentKey);
    if (responder !== undefined) {
      agents.add(responder);
      if (quiet) unsaid.add(responder);
      if (!judge.mayUse(responder)) return NOT_WIDENABLE;
    }
    // Its own label, the agents it names included: what they may use is asked on their behalf.
    if (judge.directOf(current, at, own) !== 'pass') return NOT_WIDENABLE;
    for (const parent of listOf<LabelParent>(label.parents)) {
      if (!isPlain(parent) || typeof parent.id !== 'string')
        return NOT_WIDENABLE;
      if (parent.id === '') {
        // A file the run read holds what the run that wrote it read: each version that run wrote is walked.
        const runId = writingRunOf(parent);
        const writers = runId === undefined ? [] : judge.wroteFilesOf(runId);
        if (writers.length === 0) return NOT_WIDENABLE;
        for (const writer of writers) {
          const wrote = judge.rows.get(writer.id);
          if (!wrote) return NOT_WIDENABLE;
          const deeper = walk(wrote, writer.ver, false);
          if (deeper !== undefined) return deeper;
        }
        continue;
      }
      const p = judge.rows.get(parent.id);
      if (!p || p.messageType === SHARED_ANSWER) return NOT_WIDENABLE;
      const deeper = walk(p, parent.ver, false);
      if (deeper !== undefined) return deeper;
    }
    return undefined;
  };
  const walked = walk(start, ver, ver === versionOf(start));
  if (walked !== undefined || agents.size === 0) return walked;

  const keys = [...agents].sort();
  const service = await Promise.all(
    keys.map((key) =>
      deps.isServiceAgent(judge.reader, key).catch(() => undefined),
    ),
  );
  if (service.includes(true)) return AGENT_CONTENT;
  if (service.some((answer) => answer !== false)) return NOT_WIDENABLE;
  // The agent of the chat it is read in: its asker must still be able to use it, whatever the labels name.
  if (agentKeys.some((key) => !judge.mayUse(key))) return NOT_WIDENABLE;
  // A grant that names nobody reaches nobody: there is no one to ask about.
  if (grantees?.length === 0) return undefined;
  const staysWith: string[] = [];
  for (const key of keys) {
    const skill =
      skilled.has(key) ||
      (unsaid.has(key) &&
        (await deps
          .hasClosedSkill(judge.reader, key)
          .catch(() => undefined)) !== false);
    const owns =
      !skill &&
      (await deps.ownsAgent(judge.reader, key).catch(() => undefined)) === true;
    if (!owns) staysWith.push(key);
  }
  if (staysWith.length === 0) return undefined;
  // Who it would reach can't be told: it goes to nobody.
  if (grantees === undefined) return AGENT_CONTENT;
  const orgId = judge.reader.orgId;
  const uses = await eachAtMost(
    grantees.flatMap((userId) => staysWith.map((key) => ({ userId, key }))),
    PEOPLE_AT_ONCE,
    ({ userId, key }) =>
      deps
        .canUseAgent({ userId, orgId, identity: ON_BEHALF_OF_READER }, key)
        .catch(() => undefined),
  );
  return uses.every((use) => use === true) ? undefined : AGENT_CONTENT;
}

/** One version behind an answer being shared in its chat. */
interface BehindVersion {
  row: ReaderRow;
  ver: string;
  /** The row's current text, checked against its label: the answer being shared itself. */
  own: boolean;
  /** Its label; undefined for one from before labels, which only a share in the chat can stand in for. */
  label?: AnswerProvenance;
  /** The copy it was first reached through, for the answer a copy was made from. */
  via?: ReaderRow;
}

/** What the sharer needs to pass a version: nothing more, or the earlier shares it counts on. */
type Opened = ReadonlyMap<string, VersionRef> | undefined;

/**
 * The walk for a share in the chat: every version behind `start` is read first, below shares too, for what is never
 * shared whoever can open it (a service agent's work no label says is its, a shared sign-in's, a label that can't be
 * relied on) and for the agents the share must stay with (one whose skill text the run was given, and a service agent
 * whose own account a labelled run read or acted on); then whether the sharer passes each version by their own access,
 * or by a share in `here` that already reaches everyone of `audience` (`reachesIn`). A question or a note given as text
 * that every reader of `room` reads passes as it is.
 */
async function walkInChat(
  judge: Judge,
  deps: VisibilityDeps,
  start: ReaderRow,
  ver: string,
  here: ReadonlySet<string>,
  /** The chat the share reaches whoever reads (`roomSharedIn`). */
  room: string | undefined,
  /** The agents of the row and of the chat it is read in. */
  agentKeys: readonly string[],
  session: ReaderSession | undefined,
  /** Whom the share would reach in the chat. */
  audience: ChatAudience,
): Promise<WidenResult> {
  const behind = versionsBehind(judge, start, ver);
  const agents = new Set<string>(agentKeys);
  const staysWith = new Set<string>();
  /** Service agents a label behind it names as such: what their own account read or did stays with their users. */
  const serviceWork = new Set<string>();
  let signIn = false;
  for (const { row, label } of behind.versions.values()) {
    const direct: Plain = isPlain(label?.direct) ? label.direct : {};
    const named = listOf<unknown>(direct.agents);
    const searchedAs = listOf<unknown>(direct.saVrids);
    if (searchedAs.some(isSharedSignIn)) signIn = true;
    // What an identity read that no service entry of the same label names can't be placed with anyone's users.
    if (
      !searchedAs.every(isSharedSignIn) &&
      !named.some((agent) => isPlain(agent) && agent.kind === 'service')
    )
      return AGENT_CONTENT;
    for (const agent of named) {
      const key = isPlain(agent) ? idOf(agent.key) : undefined;
      if (
        !isPlain(agent) ||
        key === undefined ||
        (agent.kind !== 'config' && agent.kind !== 'service')
      )
        return AGENT_CONTENT;
      agents.add(key);
      if (agent.kind === 'service') {
        serviceWork.add(key);
        staysWith.add(key);
      } else if (agent.skill === true) staysWith.add(key);
    }
    const responder = idOf(row.respondingAgentKey);
    if (responder !== undefined) agents.add(responder);
  }
  const keys = [...agents];
  const service = await Promise.all(
    keys.map((key) =>
      deps.isServiceAgent(judge.reader, key).catch(() => undefined),
    ),
  );
  // A service agent whose work behind it no label says is its, as before labels, is never shared.
  if (keys.some((key, i) => service[i] === true && !serviceWork.has(key)))
    return AGENT_CONTENT;
  if (signIn) return SIGN_IN_CONTENT;
  if (
    !behind.whole ||
    keys.some(
      (key, i) =>
        service[i] !== false && !(service[i] === true && serviceWork.has(key)),
    )
  )
    return NOT_WIDENABLE;
  // The agent of the chat or thread: the sharer must still be able to use it, whatever this label names.
  if (agentKeys.some((key) => !judge.mayUse(key))) return NOT_WIDENABLE;

  const reaches = reachesIn(judge, here, audience, session);
  /** The agents a share counted on stays with, and those of the shares it counts on in turn. */
  const stay = (row: ReaderRow, at: string, seen = new Set<string>()): void => {
    const key = `${idOf(row._id) ?? ''}@${at}`;
    const standing = isCopy(row) ? judge.standingCopy(row) : row;
    if (!standing || seen.has(key)) return;
    seen.add(key);
    const consent = consentAt(standing, at);
    for (const agent of (consent && agentsOfShare(consent)) ?? [])
      staysWith.add(agent);
    for (const ref of countsOn(standing, at) ?? []) {
      const earlier = judge.rows.get(ref.id);
      if (earlier) stay(earlier, ref.ver, seen);
    }
  };

  const visiting = new Set<string>();
  const finished = new Map<string, Opened>();
  const opens = (key: string): Opened => {
    if (finished.has(key)) return finished.get(key);
    // A version met again on its own path is a loop.
    if (visiting.has(key)) return undefined;
    visiting.add(key);
    const needs = opensOnce(key);
    visiting.delete(key);
    finished.set(key, needs);
    return needs;
  };
  const opensOnce = (key: string): Opened => {
    const version = behind.versions.get(key);
    if (!version?.label) return undefined;
    const { row, ver: at, own, label } = version;
    const responder = idOf(row.respondingAgentKey);
    if (responder !== undefined && !judge.mayUse(responder)) return undefined;
    if (judge.directOf(row, at, own) !== 'pass') return undefined;
    const needs = new Map<string, VersionRef>();
    for (const parent of listOf<LabelParent>(label.parents)) {
      if (!isPlain(parent) || typeof parent.id !== 'string' || parent.id === '')
        return undefined;
      const p = judge.rows.get(parent.id);
      if (!p) return undefined;
      // A person's words that every reader of the room reads, as a reply gives them: nothing is behind them, and no
      // share is counted on for them (`readByTheRoom`).
      if (
        parent.mode === 'text' &&
        parent.ver === LEGACY_LABEL_VER &&
        readByTheRoom(p, room)
      )
        continue;
      // A copy is the answer it was made from, for someone who reads that where it is and can open it whole.
      const given = !isCopy(p)
        ? { id: parent.id, ver: parent.ver }
        : judge.readsOriginalOf(p)
          ? originalOf(p)
          : undefined;
      const deeper = given && opens(closureKey(given.id, given.ver));
      if (deeper) {
        for (const [k, ref] of deeper) needs.set(k, ref);
        continue;
      }
      if (!reaches(p, parent.ver)) return undefined;
      const ref = { id: parent.id, ver: isCopy(p) ? '' : parent.ver };
      needs.set(closureKey(ref.id, ref.ver), ref);
    }
    return needs;
  };
  const needs = opens(closureKey(idOf(start._id) ?? '', ver));
  if (!needs) return NOT_WIDENABLE;
  for (const ref of needs.values()) {
    const earlier = judge.rows.get(ref.id);
    if (earlier) stay(earlier, ref.ver);
  }
  // A version too old to say what its run was given, by a service agent, is refused there.
  const refused = await stayForUnsaid(
    judge,
    deps,
    behind,
    session,
    new Set(keys.filter((_, i) => service[i] === false)),
    staysWith,
  );
  if (refused) return refused;
  return {
    ok: true,
    ...(staysWith.size > 0 && { limitedTo: [...staysWith].sort() }),
    ...(serviceWork.size > 0 && { serviceWork: [...serviceWork].sort() }),
    ...(needs.size > 0 && {
      on: [...needs.keys()].sort().map((key) => {
        const ref = needs.get(key) as VersionRef;
        return { row: ref.id, ver: ref.ver };
      }),
    }),
  };
}

/** Whom a share in the chat would reach: every member now and later, or the people of it named. */
type ChatAudience = 'everyone' | { userIds: readonly string[] };

/** The audience a share in the chat is checked for (`walkInChat`): its people when it names them, else everyone. */
const chatAudienceOf = (audience: WidenAudience): ChatAudience =>
  typeof audience === 'object' && 'userIds' in audience
    ? { userIds: audience.userIds }
    : 'everyone';

/**
 * Whether a share stopped for `stopped` (whom, one by one; undefined when that can't be read) leaves nobody of `audience`
 * out: for everyone in the chat, it was stopped for nobody.
 */
const takesIn = (
  stopped: readonly string[] | undefined,
  audience: ChatAudience,
): boolean =>
  stopped !== undefined &&
  (audience === 'everyone'
    ? stopped.length === 0
    : audience.userIds.every((id) => !stopped.includes(id)));

/**
 * Whether the share of `ver` of `row` reaches everyone `audience` names: shared with everyone in its chat, all but whom
 * it was stopped for; shared with people, at the version shared, each of them by the membership they hold in `session`
 * now, and its own asker, who made it and was given that version in the first place. A share with people reaches nobody
 * added later, so never everyone in the chat.
 */
const consentTakesIn = (
  row: ReaderRow,
  ver: string,
  audience: ChatAudience,
  session: ReaderSession | undefined,
): boolean => {
  const consent = consentAt(row, ver);
  if (!consent) return false;
  const scope = consent.scope ?? 'everyone';
  if (scope === 'everyone')
    return takesIn(stoppedFor(consent.except), audience);
  if (
    scope !== 'people' ||
    audience === 'everyone' ||
    session === undefined ||
    ver !== versionOf(row)
  )
    return false;
  const to = listOf<unknown>(row.consentTo);
  const asker = idOf(row.requestedBy);
  return audience.userIds.every(
    (userId) =>
      userId === asker ||
      to.some(
        (entry) =>
          isPlain(entry) &&
          idOf(entry.userId) === userId &&
          sameMembership(
            entry.memberSince,
            memberSinceOf(session, userId),
            teamWaysOf(session),
          ),
      ),
  );
};

/**
 * Whether an earlier share, or a copy, that a share in the chat would count on already reaches everyone that share would
 * (`audience`), whole: it is in `here` (a copy's shares may be in the agent `thread` whose answer it shows), it covers
 * the sharer, it takes in everyone of `audience` (`consentTakesIn`; a copy, everyone in its chat but whom it was stopped
 * for, as the copy that took its place does for one taken out), and so does each share it counts on. Asked of each
 * share the walk meets, never of what it gathered: the sharer's own access is tried first wherever it opens a version,
 * whoever the share is for.
 */
function reachesIn(
  judge: Judge,
  here: ReadonlySet<string>,
  audience: ChatAudience,
  session: ReaderSession | undefined,
): (row: ReaderRow, at: string, thread?: string) => boolean {
  const counted = new Map<string, boolean>();
  const reaches = (row: ReaderRow, at: string, thread?: string): boolean => {
    const key = `${idOf(row._id) ?? ''}@${at}|${thread ?? ''}`;
    const known = counted.get(key);
    if (known !== undefined) return known;
    counted.set(key, false);
    const standing = isCopy(row) ? judge.standingCopy(row) : row;
    const where = idOf(standing?.sessionId) ?? '';
    const below = isCopy(standing) ? threadOfCopy(standing) : thread;
    const reached =
      standing !== undefined &&
      (here.has(where) || where === thread) &&
      (isCopy(standing)
        ? judge.copyShows(standing) &&
          takesIn(
            stoppedFor(
              isPlain(standing.sharedFrom)
                ? standing.sharedFrom.notTo
                : undefined,
            ),
            audience,
          )
        : judge.covered(standing, at, thread) &&
          consentTakesIn(standing, at, audience, session)) &&
      (countsOn(standing, at)?.every((ref) => {
        const earlier = judge.rows.get(ref.id);
        return earlier !== undefined && reaches(earlier, ref.ver, below);
      }) ??
        false);
    counted.set(key, reached);
    return reached;
  };
  return reaches;
}

/** The earlier shares that the share of `ver` of a row, or a copy, counts on; undefined when they can't be read. */
const countsOn = (
  row: ReaderRow,
  ver: string,
): readonly VersionRef[] | undefined =>
  isCopy(row) ? copyCountedOn(row) : countedOn(consentAt(row, ver)?.on);

/** The answer a copy was made from, for a share's check: one from before versions were kept is read as from before labels. */
const originalOf = (copy: ReaderRow): VersionRef | undefined => {
  const from = copiedFrom(copy);
  return (
    from && { id: from.id, ver: from.ver === '' ? LEGACY_LABEL_VER : from.ver }
  );
};

/** What `saVrids` names for a result read with a sign-in an administrator shares (the AI backend's prefix). */
const isSharedSignIn = (value: unknown): boolean =>
  typeof value === 'string' && value.startsWith('shared-sign-in:');

/**
 * Adds to `staysWith` the agents a share must stay with for what no label says: those of the versions behind it whose
 * labels are too old to say whether their runs were given skill text their asker can't open, or that have none, while the
 * agent's own record says it has a skill now that the sharer can't open, or can't be read. Each is asked once. Returns the
 * refusal when such a version is by an agent nobody can name, or by one, not among the `agents` known to be none, that is
 * or may be a service agent.
 */
async function stayForUnsaid(
  judge: Judge,
  deps: VisibilityDeps,
  behind: ReturnType<typeof versionsBehind>,
  session: ReaderSession | undefined,
  agents: ReadonlySet<string>,
  staysWith: Set<string>,
): Promise<WidenResult | undefined> {
  const quiet = [...behind.versions.values()].filter(
    ({ row, label }) =>
      isLabelledType(row) && (!label || label.tagset < SKILLS_SAID_SINCE),
  );
  // Beside the agents a version names: the one whose chat it sits in, the chat read, or any for one with no label.
  const readIn = idOf(session?._id);
  const elsewhere = new Set<string>();
  for (const { row, label } of quiet) {
    const at = idOf(row.sessionId);
    if (!label && at !== undefined && at !== readIn) elsewhere.add(at);
  }
  const chats =
    elsewhere.size === 0
      ? undefined
      : await deps
          .chats(judge.reader.orgId, [...elsewhere])
          .catch(() => undefined);
  const unsaid = new Set<string>();
  for (const { row, label } of quiet) {
    for (const agent of label?.direct.agents ?? []) unsaid.add(agent.key);
    const responder = idOf(row.respondingAgentKey);
    if (responder !== undefined) unsaid.add(responder);
    const at = idOf(row.sessionId) ?? '';
    const chat = at === readIn ? session : label ? undefined : chats?.get(at);
    const chatAgent = idOf(chat?.agentKey);
    if (chatAgent !== undefined) unsaid.add(chatAgent);
    // An agent's thread that does not say which agent's, or a chat that can't be read, with no label to say whose it was.
    else if (chat ? chat.agentRoomId != null : !label) return NOT_WIDENABLE;
  }
  const said = await Promise.all(
    [...unsaid].map(async (key) => {
      const service = agents.has(key)
        ? false
        : await deps.isServiceAgent(judge.reader, key).catch(() => undefined);
      if (service === false && !staysWith.has(key)) {
        const closed = await deps
          .hasClosedSkill(judge.reader, key)
          .catch(() => undefined);
        if (closed !== false) staysWith.add(key);
      }
      return service;
    }),
  );
  if (said.includes(true)) return AGENT_CONTENT;
  return said.some((service) => service !== false) ? NOT_WIDENABLE : undefined;
}

/**
 * Every version behind `ver` of `start` that `judge`'s tree holds, below shares too, itself first. `whole` is whether
 * each could be read and has a label to rely on, or is from before labels.
 */
function versionsBehind(
  judge: Judge,
  start: ReaderRow,
  ver: string,
): { versions: ReadonlyMap<string, BehindVersion>; whole: boolean } {
  const versions = new Map<string, BehindVersion>();
  let whole = true;
  const todo: Array<{
    row: ReaderRow;
    ver: string;
    own: boolean;
    via?: ReaderRow;
  }> = [{ row: start, ver, own: ver === versionOf(start) }];
  for (let next = todo.shift(); next !== undefined; next = todo.shift()) {
    const { row, ver: at, own, via } = next;
    const key = closureKey(idOf(row._id) ?? '', at);
    if (versions.has(key)) continue;
    const { label, state, short } = versionAt(row, at, own);
    versions.set(key, {
      row,
      ver: at,
      own,
      ...(label && { label }),
      ...(via && { via }),
    });
    if ((state !== 'ok' && state !== 'legacy') || short) whole = false;
    const named: Array<VersionRef & { via?: ReaderRow }> = [];
    for (const parent of listOf<LabelParent>(label?.parents)) {
      if (!isPlain(parent) || typeof parent.id !== 'string') {
        whole = false;
        continue;
      }
      const p = judge.rows.get(parent.id);
      // Behind a copy is the answer it was made from, whether or not it is still in the chat; behind a file, the answer
      // whose run wrote it.
      const runId = parent.id === '' ? writingRunOf(parent) : undefined;
      const refs =
        parent.id === ''
          ? judge.wroteFilesOf(runId ?? '')
          : [isCopy(p) ? originalOf(p) : parent];
      if (refs.length === 0) whole = false;
      for (const ref of refs) {
        if (ref && typeof ref.ver === 'string')
          named.push(isCopy(p) ? { ...ref, via: p } : ref);
        else whole = false;
      }
    }
    for (const ref of named) {
      const behind = judge.rows.get(ref.id);
      if (behind && !isCopy(behind))
        todo.push({
          row: behind,
          ver: ref.ver,
          own: false,
          ...(ref.via && { via: ref.via }),
        });
      else whole = false;
    }
  }
  return { versions, whole };
}

/** People a share's check judges at once. */
const PEOPLE_AT_ONCE = 8;

/** `work` for each item, at most `limit` at a time; the results in the items' order. */
async function eachAtMost<T, R>(
  items: readonly T[],
  limit: number,
  work: (item: T) => Promise<R>,
): Promise<R[]> {
  const out = new Array<R>(items.length);
  let next = 0;
  const runner = async (): Promise<void> => {
    while (next < items.length) {
      const i = next;
      next += 1;
      out[i] = await work(items[i] as T);
    }
  };
  await Promise.all(
    Array.from({ length: Math.min(limit, items.length) }, runner),
  );
  return out;
}

// ---- what a reader is given ------------------------------------------------------------------------------

/** What a hidden row keeps: which row it is, where and when, never anything its text or length could tell. */
export function hiddenView(row: ReaderRow & Plain): Record<string, unknown> {
  const out: Record<string, unknown> = {
    _id: row._id,
    // A failed run that hides looks like any other hidden answer; a card stays a card.
    messageType: row.messageType === 'tool_call' ? 'tool_call' : 'bot_response',
    content: '',
    contentFormat: 'MARKDOWN',
    citations: [],
    attachments: [],
    referenceData: [],
    followUpQuestions: [],
    reasoning: [],
    tools: [],
    parts: [],
  };
  for (const field of [
    'sessionId',
    'seq',
    'changeRev',
    'createdAt',
    'updatedAt',
    'inReplyTo',
    'requestedBy',
    'senderId',
  ] as const) {
    if (row[field] !== undefined) out[field] = row[field];
  }
  return out;
}

/**
 * What a row that is not the reader's at all (`RowVerdict.absent`) is handed on as, by a read that keeps its rows in
 * step: which row it is and its kind, for the list to leave it out (`withoutAbsent`). No text, author, place or time.
 */
export function absentRow(row: ReaderRow & Plain): Record<string, unknown> {
  return {
    _id: row._id,
    messageType: row.messageType,
    absent: true,
  };
}

/** Whether a row a read handed on is one the reader is not given at all (`absentRow`). */
export const isAbsent = (row: object): boolean =>
  (row as Plain).absent === true;

/** The rows a reader is given: every one but those that are not theirs at all (`absentRow`). */
export const withoutAbsent = <M extends object>(rows: readonly M[]): M[] =>
  rows.filter((m) => !isAbsent(m));

/** What anyone but its asker reads of a failed run, past the app, which says it in their language and by name. */
export const FAILED_FOR_OTHERS =
  "This question couldn't be answered. Only the person who asked can see why.";

/**
 * Someone else's failed run as a chat's readers get it: whose question it was and that it failed. Nothing else of it, and
 * the same whatever it read and whatever they may open, so it says nothing of either.
 */
const failedRowFor = (row: ReaderRow & Plain): Record<string, unknown> => ({
  ...hiddenView(row),
  messageType: 'error',
  content: FAILED_FOR_OTHERS,
  reasonWithheld: true,
});

const HIDDEN_LOST =
  "This answer is hidden because it used a source you don't have access to, for example a connector or file whose sharing was changed. Ask your admin if you need it.";
export const HIDDEN_UNCHECKED =
  "We couldn't check your access to the sources this answer used, so it's hidden for now. Try again in a moment.";

/**
 * What a reader is told of someone else's hidden answer, by the marker's reason: one class, never which source, tool or
 * earlier answer it was. Every reason with no words of its own here reads as `no_access`.
 */
const NOT_THEIRS = {
  no_access:
    "You can't see this answer. It used content you don't have access to.",
  // What it was made from is not all known, and never will be: trying again changes nothing.
  // `ANSWER_UNNAMED`'s reason, spelled out: its file may still be loading when this map is made.
  sources_not_known:
    "Not everyone in this chat can see this answer, because its sources aren't known. Ask the question yourself to get an answer from what you can open.",
  // Read with the asker's own sign-in, tools or skills, or by a service agent on them: whose access, never what.
  personal:
    "You can't see this answer. It was made with the access of the person who asked. Ask the question yourself to get an answer from what you can open.",
  agent: "You can't see this answer. It used an agent you can't use.",
  deleted: "You can't see this answer. A source it used was deleted.",
  stopped: 'The person who asked stopped this answer.',
} as const;
type NotTheirs = keyof typeof NOT_THEIRS;

const notTheirsReason = (
  row: ReaderRow & Plain,
  reason: HiddenReason | undefined,
): NotTheirs => {
  if (reason === 'personal' || reason === 'agent' || reason === 'deleted')
    return reason;
  if (reason === 'unnamed') return ANSWER_UNNAMED.reason;
  // Stopped before its label came, or before the label was whole (the run's last event never came), so nothing says
  // what the kept text was made from: its asker stopped it.
  if (
    (reason === 'label_missing' || reason === 'label_incomplete') &&
    row.status === 'stopped' &&
    ['missing', 'incomplete'].includes(labelStateOf(row))
  )
    return 'stopped';
  // A run whose work can't all be accounted for (code it ran, a connector action, an MCP tool) may have read nothing
  // the reader lacks: what is true of it is whose access made it, never that it used content they can't open.
  if (reason === 'label_incomplete') return 'personal';
  // An earlier answer hidden from the reader, or a label that can't be relied on, reads as restricted sources: the
  // note never tells whether it built on something shared only with its asker, or a run failed.
  return 'no_access';
};

/**
 * A hidden row as a reader gets it: its fixed fields (`hiddenView`), the fixed text and the marker the app shows a
 * hidden answer by. The readers of a copy whose share ended lost it (`no_longer_accessible`); an answer never hides from
 * its own asker (`judgeRows`), and anyone else is told one class of reason (`NOT_THEIRS`): what they can't
 * open (`no_access`), its asker's own access (`personal`), an agent they can't use (`agent`), a deleted source
 * (`deleted`), or its asker's stop (`stopped`); a check that could not run says so, as it is worth trying again. A card
 * hides the same way. With no reader named, as lost, unless what it was made from is not known: then nobody lost
 * anything. An answer whose own row says it was removed with a deleted source
 * (`sourceRemoved`) is told as that first, whatever hid it: no access anyone could give brings it back.
 */
export function hiddenRowFor(
  row: ReaderRow & Plain,
  verdict: Pick<RowVerdict, 'verdict' | 'reason'>,
  reader?: { userId: string; ownerId?: string },
): Record<string, unknown> {
  if (
    row.sourceRemoved === true &&
    row.messageType !== 'tool_call' &&
    !isCopy(row)
  )
    return {
      ...hiddenView(row),
      content: NOT_THEIRS.deleted,
      sourceRemoved: true,
      answerHidden: { ...REDACTED, reason: 'deleted' },
    };
  const unchecked =
    verdict.verdict === 'unchecked' || verdict.reason === 'check_failed';
  // An asker's own answer never hides from them (`judgeRows`): "lost" is a copy's whose share ended, or no reader's.
  // Lost to a deleted source alone, it says so: nobody's access can bring it back. Nor can it where its sources are not
  // known: an admin asked for it, as `HIDDEN_LOST` says, would find nothing closed.
  const lost =
    isCopy(row) ||
    (reader === undefined &&
      verdict.reason !== 'deleted' &&
      verdict.reason !== 'unnamed');
  const why = notTheirsReason(row, verdict.reason);
  return {
    ...hiddenView(row),
    ...(isCopy(row) && hiddenCopy(row)),
    content: unchecked
      ? HIDDEN_UNCHECKED
      : lost
        ? HIDDEN_LOST
        : NOT_THEIRS[why],
    answerHidden: unchecked
      ? { ...ANSWER_UNCONFIRMED }
      : lost
        ? { ...ANSWER_LOST }
        : { ...REDACTED, reason: why },
  };
}

/**
 * What a shared copy keeps beside its place once a share it counts on ended: that it is one, who shared it and when, as
 * its readers were told while it showed. Never the question it carried.
 */
const hiddenCopy = (copy: ReaderRow & Plain): Record<string, unknown> => {
  const from: Plain = isPlain(copy.sharedFrom) ? copy.sharedFrom : {};
  const { sharedBy, sharedAt, fromAgentThread } = from;
  return {
    messageType: SHARED_ANSWER,
    authorUserId: copy.authorUserId,
    sharedQuestion: '',
    sharedFrom: {
      sharedBy,
      sharedAt,
      ...(fromAgentThread === true && { fromAgentThread }),
    },
  };
};

/** A file an answer made, as its text marks it: `::artifact[…]`, or the older download marker. */
export const FILE_MADE = /::(?:artifact|download_conversation_task)\[/;

/**
 * An answer shared with the reader: its text alone, never its sources, citations, steps or files. That it made a file
 * is said (`filesKept`), so its words about one point at something, never which file.
 */
export function consentedView(
  row: ReaderRow & Plain,
  deps: Pick<VisibilityDeps, 'sharedText'> = configured,
): Record<string, unknown> {
  if (row.messageType === SHARED_ANSWER) {
    const {
      citations: _c,
      referenceData: _r,
      parts: _p,
      tools: _t,
      reasoning: _s,
      removedFrom: _f,
      again: _a,
      ...rest
    } = row;
    const copy = copyInWords(rest);
    if (!isPlain(copy.sharedFrom)) return copy;
    // What a copy counts on is for the check alone.
    const { on: _o, ...sharedFrom } = copy.sharedFrom;
    return { ...copy, sharedFrom };
  }
  let text: string;
  const stored = withoutWaitingLine(row);
  try {
    text = deps.sharedText(stored);
  } catch {
    text = '';
  }
  return {
    ...hiddenView(row),
    content: text,
    sharedWithYou: true,
    // How sure the model was is said of the text the reader is given, as a shared copy keeps it.
    ...(typeof row.confidence === 'string' && { confidence: row.confidence }),
    ...(FILE_MADE.test(stored) && { filesKept: true }),
  };
}

// A sub-agent's approval card sits in the parts of the sub-agent's own part.
const MAX_CARD_DEPTH = 4;

const isText = (value: unknown): value is string =>
  typeof value === 'string' && value !== '';

/**
 * How a card reads to someone other than its asker: from how the asker answered it (`approvalAnswered`, stored on
 * its row when the answer was taken), or, unanswered, from its expiry as of now, which needs no write.
 */
const cardStatus = (
  answered: unknown,
  expiresAt: number,
  now: number,
): string => {
  if (isPlain(answered) && answered.decision === 'denied') return 'denied';
  if (isPlain(answered) && answered.decision === 'approved') {
    return answered.ran === true ? 'approved' : 'not_run';
  }
  return expiresAt <= now ? 'expired' : 'awaiting_approval';
};

/**
 * What a reader of another person's answer is given of a call that waited on that person's approval card: the tool,
 * its server and when the card expires, which the app's line about the card names, the ids the app keys the card and
 * its call by, and how the card stands (`cardStatus`). Marked `stub`, so the app draws it as that line and never as a
 * step of someone else's run. Never the call's arguments or result, nor what a restricted card says the call would
 * send.
 */
function approvalCardStub(
  part: Plain,
  answered: unknown,
  now: number,
): Plain | undefined {
  const approval = part.approval;
  if (
    part.status !== 'awaiting_approval' ||
    typeof part.approvalAnswer === 'string' ||
    !isPlain(approval)
  ) {
    return undefined;
  }
  const { approvalId, serverName, toolName, toolTitle, expiresAt } = approval;
  if (
    !isText(approvalId) ||
    !isText(serverName) ||
    !isText(toolName) ||
    typeof expiresAt !== 'number'
  ) {
    return undefined;
  }
  return {
    type: 'tool_call',
    ...(isText(part.toolCallId) && { toolCallId: part.toolCallId }),
    stub: true,
    status: cardStatus(answered, expiresAt, now),
    approval: {
      approvalId,
      serverName,
      toolName,
      ...(isText(toolTitle) && { toolTitle }),
      expiresAt,
    },
  };
}

/** `approvalCardStub` of every call in `parts` that waited on its asker's card, a sub-agent's included. */
const approvalCardStubs = (
  parts: unknown,
  answered: unknown,
  now: number,
  depth = 0,
): Plain[] =>
  Array.isArray(parts) && depth < MAX_CARD_DEPTH
    ? (parts as unknown[]).flatMap((part): Plain[] => {
        if (!isPlain(part)) return [];
        const stub =
          part.type === 'tool_call'
            ? approvalCardStub(part, answered, now)
            : undefined;
        return stub
          ? [stub]
          : approvalCardStubs(part.parts, answered, now, depth + 1);
      })
    : [];

/**
 * The line for each of an answer's calls that waited on its asker's card (`approvalCardStub`), read from the row as it
 * is stored: what anyone else reading the answer is given of those calls.
 */
export const cardStubsOf = (
  stored: object,
  now: number = Date.now(),
): Plain[] => {
  const { parts, approvalAnswered } = stored as Plain;
  return approvalCardStubs(parts, approvalAnswered, now);
};

/** Whether a card of the answer still waits for its asker: not answered, and not past its expiry (`cardStatus`). */
export const waitsForApproval = (
  row: object,
  now: number = Date.now(),
): boolean => {
  const { parts, approvalAnswered } = row as Plain;
  return approvalCardStubs(parts, approvalAnswered, now).some(
    (card) => card.status === 'awaiting_approval',
  );
};

/** Whether a call in `parts` asked on a card, however it went since (a fork settles its copy), a sub-agent's included. */
const holdsCard = (parts: unknown, depth = 0): boolean =>
  Array.isArray(parts) &&
  depth < MAX_CARD_DEPTH &&
  (parts as unknown[]).some(
    (part) =>
      isPlain(part) &&
      ((part.type === 'tool_call' &&
        (part.status === 'awaiting_approval' || isPlain(part.approval))) ||
        holdsCard(part.parts, depth + 1)),
  );

/** How the line that closes a run stopped on a card starts (the AI backend's `parked_turn.WAITING_PREFIX`). */
const WAITING_PREFIX = 'Waiting for your approval to run ';

const isWaitingLine = (line: string): boolean => {
  const words = line.trim();
  return words.startsWith(WAITING_PREFIX) && words.endsWith('.');
};

/**
 * `text` of an answer, by default its own, as anyone but its asker may be given it: without the line that closes a run
 * stopped on the asker's approval card. It speaks to the asker alone, so anyone else would read that the approval is
 * theirs, and it names the tool and its server. The asker's page draws the card in its place, and a reader of the whole
 * answer has the card's stub. Only an answer whose transcript holds a card, or that comes with none to say, has the line.
 */
export function withoutWaitingLine(
  row: object,
  text: unknown = (row as Plain).content,
): string {
  if (typeof text !== 'string') return '';
  const { parts } = row as Plain;
  if (
    !text.includes(WAITING_PREFIX) ||
    (Array.isArray(parts) && !holdsCard(parts))
  )
    return text;
  const lines = text.split('\n');
  const kept = lines.filter((line) => !isWaitingLine(line));
  return kept.length === lines.length ? text : kept.join('\n').trim();
}

/**
 * A shared copy without that line, which one made of a waiting run held before such a run had nothing to share. A copy
 * keeps no transcript to say whether its answer held a card.
 */
const copyInWords = <T extends object>(copy: T): T => {
  const { content } = copy as Plain;
  return typeof content === 'string'
    ? { ...copy, content: withoutWaitingLine({ content }) }
    : copy;
};

/**
 * A text part of `row` as anyone but its asker is given it: without the run that wrote it, which is its asker's, and
 * without the line for its asker alone (`withoutWaitingLine`); none that held that line alone.
 */
export const othersTextPart = (row: object, part: unknown): unknown[] => {
  if (!isPlain(part)) return [part];
  const { runId: _run, ...rest } = part;
  if (typeof rest.content !== 'string') return [rest];
  const content = withoutWaitingLine(row, rest.content);
  if (content === rest.content) return [rest];
  return content === '' ? [] : [{ ...rest, content }];
};

/**
 * Whether an answer as stored holds steps of its run that nobody but its asker is given: reasoning, tools, or any part
 * of its transcript but its text.
 */
export const holdsSteps = (row: object): boolean => {
  const x = row as Plain;
  return (
    (Array.isArray(x.reasoning) && x.reasoning.length > 0) ||
    (Array.isArray(x.tools) && x.tools.length > 0) ||
    (Array.isArray(x.parts) &&
      (x.parts as unknown[]).some((p) => isPlain(p) && p.type !== 'text'))
  );
};

/**
 * The text of a transcript that is its answer: the part the AI backend marked (`isFinal`). What the run said before
 * and between its steps is a step too. A transcript with no part marked, from before the mark, keeps all its text.
 */
export function answerTextParts(parts: readonly unknown[]): unknown[] {
  const text = parts.filter((p) => isPlain(p) && p.type === 'text');
  const marked = text.filter((p) => isPlain(p) && p.isFinal === true);
  return marked.length > 0 ? marked : text;
}

/**
 * Another person's answer as a reader who may see it gets it: no steps, reasoning or tool output, and none of what its
 * run said of the asker's own tools (`unavailableTools`, which offers them to connect them) or which run wrote its text.
 * A call that waited on its asker's approval card stays as a stub (`approvalCardStub`), read from `stored`, the row as it
 * is stored: the per-record view has already cut another person's parts to their text. The line such a run closes with
 * is its asker's (`withoutWaitingLine`). An answer that loses any of its steps here says so (`activityWithheld`), as one
 * the per-record view cut already does.
 */
export function withoutSteps<T extends object>(
  row: T,
  stored: object = row,
  now: number = Date.now(),
): T {
  const r = row as Plain;
  // A question or note is its author's own words, and a card is shaped for each reader where it is drawn: neither
  // carries the steps of a run.
  if (r.messageType !== 'bot_response' && r.messageType !== 'error') return row;
  const { unavailableTools: _tools, ...view }: Plain = { ...r };
  // The per-record view cuts another person's steps first: the row as stored says whether there were any.
  if (holdsSteps(r) || holdsSteps(stored)) view.activityWithheld = true;
  if ('reasoning' in view) view.reasoning = [];
  if ('tools' in view) view.tools = [];
  const kept = stored as Plain;
  if (typeof r.content === 'string')
    view.content = withoutWaitingLine(kept, r.content);
  if (Array.isArray(r.parts)) {
    view.parts = [
      ...approvalCardStubs(kept.parts, kept.approvalAnswered, now),
      ...answerTextParts(r.parts as unknown[]).flatMap((part) =>
        othersTextPart(kept, part),
      ),
    ];
  }
  return view as T;
}

/** The files of a message added to a run. */
const filesOf = (part: Plain): Plain[] =>
  Array.isArray(part.attachments)
    ? (part.attachments as unknown[]).filter(isPlain)
    : [];

/** Whether a message added to `row`'s run is someone else's than `userId`: the row is a copy of that person's answer. */
const addedByAnother = (row: Plain, userId: string): boolean =>
  Array.isArray(row.parts) &&
  (row.parts as unknown[]).some(
    (part) =>
      isPlain(part) &&
      isTakenInput(part) &&
      typeof part.askedBy === 'string' &&
      part.askedBy !== userId,
  );

export interface EarlierRepliesOptions {
  /** The chat's owner: rows from before authorship was stored are theirs. */
  ownerId?: string;
  known?: Readable;
  appConfig?: AppConfig;
  timeoutMs?: number;
  deps?: Partial<VisibilityDeps>;
}

/**
 * `views` of other people's answers, each with the replies its run finished before the last one and the messages its
 * asker added, where `viewer` can open everything that run read and the files those replies came after
 * (`filesBehindEarlier`). The run's list decides (`allItRead`), as it is stored:
 * an answer with no such list stays as it is, with its last reply. So does one that is hidden or shown through a share,
 * and one whose transcript marks no last reply. An added message is its asker's question: without an excerpt it quotes, and with the files the
 * reader can open; it names who added it (`askedBy`).
 *
 * A copy of another person's answer is judged the same way when it is its reader's own row (`addedByAnother`).
 */
export async function withEarlierReplies<M extends object>(
  viewer: Reader,
  stored: readonly object[],
  views: M[],
  opts: EarlierRepliesOptions = {},
): Promise<M[]> {
  const rows = stored as ReadonlyArray<ReaderRow & Plain>;
  const asked = views.flatMap((given, i) => {
    const row = rows[i];
    const view = given as Plain;
    if (
      row?.messageType !== 'bot_response' ||
      view.messageType !== 'bot_response' ||
      isPlain(view.answerHidden) ||
      // Shared with them is the answer's text, and nothing else of the run.
      view.sharedWithYou === true ||
      row.sourceRemoved === true ||
      !Array.isArray(view.parts) ||
      !Array.isArray(row.parts)
    )
      return [];
    const parts = (row.parts as unknown[]).map((part) =>
      isPlain(part) ? part : null,
    );
    // Shown with its messages already: the reader's own. Someone else's, or a copy of theirs, is judged all the same.
    const whole = (view.parts as unknown[]).some(
      (part) => isPlain(part) && isTakenInput(part),
    );
    return parts.some(isTakenInput) &&
      parts.some((part) => part?.type === 'text' && part.isFinal === true) &&
      (!whole ||
        answerOfAnother(row, viewer, opts.ownerId) ||
        addedByAnother(row, viewer.userId))
      ? [{ i, row, view, parts }]
      : [];
  });
  if (asked.length === 0) return views;
  const reads = await conversationExtensions()
    .views.runReads(
      asked.map(({ row }) => row),
      viewer.orgId,
    )
    .catch(() => []);
  // A file handed to the run with a message is behind each reply after it, whether or not the run's list names it.
  const lists = asked.map(({ parts }, n) => {
    const read = allItRead(reads[n]);
    const files = filesBehindEarlier(
      parts.flatMap((part) =>
        part !== null && isTakenInput(part) ? [part] : [],
      ),
    );
    return read === undefined || files === undefined
      ? undefined
      : [...read, ...files];
  });
  const ids = new Set(
    asked.flatMap(({ parts }, n) => {
      const list = lists[n];
      if (list === undefined) return [];
      const files = parts.flatMap((part) =>
        part !== null && isTakenInput(part) ? filesOf(part) : [],
      );
      return [...list, ...files.map((file) => file.recordId).filter(isText)];
    }),
  );
  const open: ReadonlySet<string> =
    ids.size === 0
      ? ids
      : await depsFor(viewer, { ...configured, ...opts.deps })
          .readable(
            viewer,
            [...ids],
            opts.timeoutMs ?? DEFAULT_CHECK_TIMEOUT_MS,
            opts.known,
            opts.appConfig,
          )
          .then((answer) => answer.readable)
          .catch(() => new Set<string>());
  const out = [...views];
  asked.forEach(({ i, row, view, parts }, n) => {
    const last = afterLastInput(
      (view.parts as unknown[]).map((part) => (isPlain(part) ? part : null)),
    );
    if (lists[n]?.every((id) => open.has(id)) !== true) {
      const lastOnly: Plain = { ...view, parts: last };
      out[i] = lastOnly as M;
      return;
    }
    const by = rowAuthorOf(row, turnOwnerOf(row, opts.ownerId));
    const earlier = finishedReplies(parts).flatMap((part): unknown[] => {
      if (part.type === 'text') return othersTextPart(row, part);
      const files = filesOf(part).filter(
        (file) => isText(file.recordId) && open.has(file.recordId),
      );
      const askedBy = isText(part.askedBy) ? part.askedBy : by;
      return [
        {
          type: part.type,
          content: conversationExtensions().views.addedText(
            withoutQuotedExcerpt(isText(part.content) ? part.content : ''),
          ),
          ...(part.messageSeq !== undefined && { messageSeq: part.messageSeq }),
          ...(files.length > 0 && { attachments: files }),
          ...(askedBy !== undefined && { askedBy }),
        },
      ];
    });
    const { activityWithheld, ...rest } = view;
    // The messages are shown now: only what is still left out was withheld.
    const withheld =
      activityWithheld === true &&
      holdsSteps({
        ...row,
        parts: parts.filter((part) => !isTakenInput(part)),
      });
    const whole: Plain = {
      ...rest,
      ...(withheld && { activityWithheld }),
      parts: [...earlier, ...last],
    };
    out[i] = whole as M;
  });
  return out;
}

/** `view` with each message added to its run saying only whether `userId` added it: who else did is not told. */
function withoutAskerIds<T extends object>(view: T, userId: string): T {
  const parts = (view as Plain).parts;
  if (
    !Array.isArray(parts) ||
    !parts.some((part) => isPlain(part) && 'askedBy' in part)
  )
    return view;
  return {
    ...view,
    parts: (parts as unknown[]).map((part) => {
      if (!isPlain(part) || !('askedBy' in part)) return part;
      const { askedBy, ...rest } = part;
      return { ...rest, askedByOther: idOf(askedBy) !== userId };
    }),
  };
}

export interface ReaderViewOptions extends VisibleRowsOptions {
  /** The chat's owner: rows from before authorship was stored are theirs. */
  ownerId?: string;
  /**
   * The per-record view of these rows (`redactMessagesFor`, or a page's own form of it): run with the same `known`,
   * so it asks nothing the reader check already asked, and given where the reader check sends its own access request.
   */
  perRecordView?: <M extends object>(
    rows: M[],
    known: Readable,
    appConfig: AppConfig | undefined,
    /**
     * What the read knows of the chat that the per-record view needs: whether it is an agent's or a project's, and which
     * agent's (`RedactOptions.agentChat`, `RedactOptions.agentKey`).
     */
    chat: { agentChat: boolean; agentKey?: string },
  ) => Promise<M[]>;
  /**
   * Which rows pass the per-record view; every row unless said. A channel with its own check of a question's
   * sources sends only the answers the label did not decide alone (`basis` other than `label`).
   */
  perRecordFor?: (row: ReaderRow, verdict: RowVerdict | undefined) => boolean;
  /** For `perRecordView` when none is given. */
  appConfig?: AppConfig;
}

/** The verdict of a row the per-record view hid, by the marker it left. */
const perRecordVerdict = (hidden: Plain): RowVerdict => ({
  verdict: hidden.reason === ANSWER_UNCONFIRMED.reason ? 'unchecked' : 'hidden',
  reason: hidden.reason === ANSWER_DELETED.reason ? 'deleted' : 'sources',
  validUntil: Date.now() + UNCHECKED_TTL_MS,
});

/** The answers a label did not decide alone: an asker's own, and those written before labels. */
export const unlabelledAnswers = (
  row: ReaderRow,
  verdict: RowVerdict | undefined,
): boolean =>
  isLabelledType(row) && (verdict === undefined || verdict.basis !== 'label');

/**
 * Rows as `viewer` may be given them: hidden rows as `hiddenRowFor`, someone else's failed run as `failedRowFor`, answers
 * shared with them as their text, every other row through the per-record view, with another person's steps left out. One
 * access request covers the reader check and the per-record view; what the earlier replies of the answers shown need
 * beside it is asked after it, and changes no verdict (`withEarlierReplies`).
 */
export async function readerView<M extends object>(
  viewer: Reader,
  session: ReaderSession | undefined,
  rows: M[],
  opts: ReaderViewOptions = {},
): Promise<{ rows: M[]; verdicts: Map<string, RowVerdict> }> {
  // The reader that stands for every member asks the access service nothing, in the label check or the per-record view.
  const known =
    viewer.everyMember === true
      ? askingNothing(opts.known?.deadline)
      : (opts.known ?? newReadable());
  const { rows: views, verdicts } = await rowViews(
    viewer,
    session,
    rows,
    opts,
    known,
  );
  const shown = await withEarlierReplies(viewer, rows, views, {
    ownerId: opts.ownerId ?? idOf(session?.userId),
    known,
    appConfig: opts.appConfig,
    timeoutMs: opts.timeoutMs,
    deps: opts.deps,
  });
  return {
    rows: shown.map((view) => asTyped(withoutAskerIds(view, viewer.userId))),
    verdicts,
  };
}

/** `readerView` before the earlier replies, with what the read has settled so far in `known`. */
async function rowViews<M extends object>(
  viewer: Reader,
  session: ReaderSession | undefined,
  rows: M[],
  opts: ReaderViewOptions,
  known: Readable,
): Promise<{ rows: M[]; verdicts: Map<string, RowVerdict> }> {
  // One clock for the read: how each card stands is read as of now.
  const now = { ...configured, ...opts.deps }.now();
  // One deadline for the whole read: the label check and the per-record view ask within it, never twice.
  known.deadline ??= Date.now() + (opts.timeoutMs ?? DEFAULT_CHECK_TIMEOUT_MS);
  const ownerId = opts.ownerId ?? idOf(session?.userId);
  const asRows = rows as unknown as Array<ReaderRow & Plain>;
  const judged = await judgeRows(viewer, session, asRows, { ...opts, known });
  const verdicts = judged.verdicts;
  /** Not the reader's at all; a row read with no id that is kept to some agent's users, unless it is theirs. */
  const isAbsentFor = (row: ReaderRow): boolean => {
    const id = idOf(row._id);
    return id === undefined
      ? agentUsersOnlyOf(row).length > 0 &&
          rowAuthorOf(row, ownerId) !== viewer.userId
      : verdicts.get(id)?.absent === true;
  };
  const appConfig = opts.appConfig ?? appConfigOf?.();
  // A project's sources fill its questions' filters as an agent's knowledge does, and a member may not open all of them.
  const chat = {
    agentChat:
      idOf(session?.agentKey) !== undefined ||
      idOf(session?.projectId) !== undefined,
    ...(idOf(session?.agentKey) !== undefined && {
      agentKey: idOf(session?.agentKey),
    }),
  };
  // An agent's or a project's chat holds its own sources, which its reader may not open: nothing is marked there.
  const closedInChat = async (): Promise<Readable | undefined> =>
    chat.agentChat
      ? undefined
      : withBrowsable(
          known,
          ownPicksOf(asRows, viewer.userId, ownerId),
          (ids) =>
            ({ ...configured, ...opts.deps }).readable(
              viewer,
              ids,
              opts.timeoutMs ?? DEFAULT_CHECK_TIMEOUT_MS,
              { ...newReadable(), deadline: known.deadline },
              appConfig,
              true,
            ),
        );
  const perRecord =
    opts.perRecordView ??
    (async <R extends object>(list: R[], settled: Readable): Promise<R[]> =>
      // With no endpoint to ask, a row that names a record fails its check and hides; one that names none is shown.
      (await redactMessagesFor(
        appConfig as AppConfig,
        viewer,
        list as unknown as ViewerMessage[],
        (m) =>
          rowAuthorOf(m as ReaderRow, turnOwnerOf(m as ReaderRow, ownerId)),
        { known: settled, ...chat },
      )) as unknown as R[]);
  if (judged.perRecord) {
    const deps = { ...configured, ...opts.deps };
    // An answer the join cut hides as built on a row from before the reader's view starts (`markBeforeJoin`), with its
    // cards: hidden as on the label path, whatever the per-record view shows of it.
    const beforeJoin = new Map(
      [...verdicts].filter(
        ([, v]) =>
          v.verdict === 'hidden' && v.reason === 'parent' && v.absent !== true,
      ),
    );
    // Whether an answer before the rows is hidden from the reader is read beside the rows' own view.
    const [shown, before] = await Promise.all([
      perRecord(rows, known, appConfig, chat),
      asRows.some((row) => answerOfAnother(row, viewer, ownerId))
        ? hiddenBefore(viewer, asRows, {
            deps,
            known,
            ownerId,
            appConfig,
            sessionId: idOf(session?._id),
            agentKey: idOf(session?.agentKey),
            timeoutMs: opts.timeoutMs,
            ...chat,
          })
        : Promise.resolve(undefined),
    ]);
    shown.forEach((m, i) => {
      const id = idOf((rows[i] as unknown as ReaderRow)._id);
      const hidden = (m as unknown as Plain).answerHidden;
      if (id === undefined || !isPlain(hidden) || isAbsentFor(asRows[i] ?? {}))
        return;
      verdicts.set(id, perRecordVerdict(hidden));
    });
    const viewedRows = withoutLabels(viewer, asRows, shown, verdicts, {
      ownerId,
      before,
      agentThread: session?.agentRoomId != null,
      now,
      checkFailed: checkFailedIn(known),
      known,
      ...chat,
    });
    for (const [id, verdict] of beforeJoin) verdicts.set(id, verdict);
    // A reply to a row that is not this reader's at all quotes nothing, as under the label rule.
    const replies = await replyVerdicts(
      viewer,
      session,
      asRows,
      verdicts,
      { ...opts, known },
      (targets) =>
        quotedByRecord(viewer, session, targets, {
          deps,
          known,
          ownerId,
          timeoutMs: opts.timeoutMs,
          now,
          agentChat: chat.agentChat,
          view: (list) => perRecord(list, known, appConfig, chat),
        }),
    );
    const closedIn = await closedInChat();
    return {
      rows: viewedRows.map((view, i) => {
        const row = asRows[i] ?? {};
        if (isAbsentFor(row)) return absentRow(row) as M;
        const id = idOf(row._id);
        const cut = id === undefined ? undefined : beforeJoin.get(id);
        if (cut !== undefined)
          return withoutSourcesRead(
            othersWithoutRunIds(
              hiddenRowFor(row, cut, {
                userId: viewer.userId,
                ownerId: turnOwnerOf(row, ownerId),
              }) as M,
              rows[i] as M,
              viewer.userId,
              ownerId,
            ),
          );
        const anothers =
          rowAuthorOf(row, turnOwnerOf(row, ownerId)) !== viewer.userId;
        // Someone else's answer to a card reads only as answered, as under the label rule. A row read with no id has no
        // verdict, so its own words tell whether it answers a card.
        const withheld =
          id === undefined
            ? anothers && answersACard(row)
            : verdicts.get(id)?.cardWithheld === true;
        return withoutHiddenReply(
          withoutSourcesRead(
            othersWithoutRunIds(
              withheld
                ? withheldCardAnswer({ ...view, content: row.content })
                : anothers
                  ? withoutQuote(view)
                  : view,
              rows[i] as M,
              viewer.userId,
              ownerId,
              closedIn,
            ),
          ),
          replies,
        );
      }),
      verdicts,
    };
  }
  const through = rows
    .map((m, i) => ({ m, i }))
    .filter(({ m }) => {
      const row = m as unknown as ReaderRow;
      const id = idOf(row._id);
      if (isAbsentFor(row)) return false;
      return (
        opts.perRecordFor?.(
          row,
          id === undefined ? undefined : verdicts.get(id),
        ) ?? true
      );
    });
  const viewed: Array<M | undefined> = new Array<M | undefined>(rows.length);
  // An answer its label alone decides says nothing of whether the service agent can still open what it read.
  const viewedByRecord = new Set(through.map(({ i }) => i));
  // Nor does a read of a chat return the label, which alone says it of a copy from before copies did (`isCopyOfAgents`).
  const copies = new Map<M, M>();
  for (const m of rows) {
    const id = idOf((m as unknown as ReaderRow)._id) ?? '';
    const labelled = { ...m, provenance: judged.stored?.get(id)?.provenance };
    if (isCopyOfAgents(labelled)) copies.set(m, labelled);
  }
  const byLabel = rows.filter(
    (m, i) =>
      !viewedByRecord.has(i) ||
      copies.has(m) ||
      asRows[i]?.messageType === 'user_query',
  );
  const asked = byLabel.map((m) => copies.get(m) ?? m);
  const lost = await agentReadsCheck(
    appConfig as AppConfig,
    viewer,
    asked,
    (m) => rowAuthorOf(m, turnOwnerOf(m, ownerId)),
    {
      ...chat,
      known,
      timeoutMs: opts.timeoutMs,
      sessionId: idOf(session?._id),
    },
  );
  const agentLost = new Map<object, object>();
  asked.forEach((given, i) => {
    const row = byLabel[i];
    const marker = lost.get(given);
    if (row !== undefined && marker !== undefined) agentLost.set(row, marker);
  });
  hideAgentLost(asRows, agentLost, verdicts, opts.freshIds);
  if (through.length > 0) {
    known.heldAgainstSteps = new Set(
      [...verdicts].flatMap(([id, v]) =>
        v.verdict === 'visible' && v.basis === 'label' ? [id] : [],
      ),
    );
    const out = await perRecord(
      through.map(({ m }) => m),
      known,
      appConfig,
      chat,
    );
    through.forEach(({ i }, n) => {
      viewed[i] = out[n];
    });
  }
  /** A share with no text, or of a run that waits on its card, shows nobody anything. */
  const sharesNothing = (row: ReaderRow & Plain, shared: Plain): boolean =>
    shared.content === '' || waitsForApproval(row, now);
  // A reply quotes nothing of an answer that is hidden in its own row.
  const quotable = new Map(verdicts);
  viewed.forEach((view, i) => {
    const row = asRows[i] ?? {};
    const id = idOf(row._id);
    if (id === undefined) return;
    // An answer shown through a share is shown as the share's text, whatever the per-record view says of it.
    if (verdicts.get(id)?.verdict === 'consented') {
      if (sharesNothing(row, consentedView(row)))
        quotable.set(id, perRecordVerdict(ANSWER_LOST));
      return;
    }
    const hidden = (view as Plain | undefined)?.answerHidden;
    if (isPlain(hidden)) quotable.set(id, perRecordVerdict(hidden));
  });
  const replies = await replyVerdicts(viewer, session, asRows, quotable, {
    ...opts,
    known,
  });
  const reader = asMember(viewer, session, opts.member);
  // Who an answer its label hides is hidden from: its asker, or someone who never had what it used.
  const hiddenFor = { userId: viewer.userId, ownerId };
  /** Someone else's failed run in a chat; in an agent's thread it hides as any answer does. */
  const othersFailure = (row: ReaderRow): boolean =>
    row.messageType === 'error' &&
    session?.agentRoomId == null &&
    rowAuthorOf(row, ownerId) !== viewer.userId;
  /** A row the per-record view let through (or did not need to see), as the reader is given it. */
  const shownView = (shown: M, row: ReaderRow & Plain): M => {
    const view = shown as unknown as Plain;
    if (view.answerHidden !== undefined) {
      const reason = (view.answerHidden as Plain).reason;
      // The per-record view, of an answer no label decided, says it as it always did.
      return hiddenRowFor(row, {
        verdict: reason === ANSWER_UNCONFIRMED.reason ? 'unchecked' : 'hidden',
        reason: reasonOfView(view),
      }) as M;
    }
    const checked = withCheckedReply(shown, replies);
    if (rowAuthorOf(row, ownerId) === viewer.userId) return checked;
    return withoutSteps(withoutQuote(checked), row, now);
  };
  const viewOf = (m: M, i: number): M => {
    const row = m as unknown as ReaderRow & Plain;
    const id = idOf(row._id);
    const verdict = id === undefined ? undefined : verdicts.get(id);
    if (isAbsentFor(row)) return absentRow(row) as M;
    if (othersFailure(row)) {
      // The row no longer says that the per-record view hid it; the verdict does, for the files its run made.
      const hidden = (viewed[i] as Plain | undefined)?.answerHidden;
      if (id !== undefined && isPlain(hidden)) {
        verdicts.set(id, perRecordVerdict(hidden));
      }
      return failedRowFor(row) as M;
    }
    if (!verdict) {
      if (!isLabelledType(row) && row.messageType !== 'tool_call') {
        const shown = shownView(viewed[i] ?? m, row);
        // Someone else's answer to a card, read with no id, holds the card's words as one with an id does: it reads
        // as answered, never with what (as the model path does).
        return id === undefined &&
          rowAuthorOf(row, ownerId) !== viewer.userId &&
          answersACard(row)
          ? withheldCardAnswer({ ...shown, content: row.content })
          : shown;
      }
      // A row read with no id has no stored label: what was shown before labels, to those it was shown to then.
      if (
        id === undefined &&
        unlabelledShownTo(reader, session, row, ownerId, judged.switchAt)
      ) {
        return shownView(viewed[i] ?? m, row);
      }
      return hiddenRowFor(row, { verdict: 'unchecked' }) as M;
    }
    if (verdict.verdict === 'hidden' || verdict.verdict === 'unchecked') {
      return hiddenRowFor(row, verdict, hiddenFor) as M;
    }
    if (verdict.verdict === 'consented') {
      const shared = consentedView(row);
      // One that shows nothing: as if it were not shared.
      return (
        sharesNothing(row, shared) &&
        rowAuthorOf(row, ownerId) !== viewer.userId
          ? hiddenRowFor(
              row,
              { verdict: 'hidden', reason: 'sources' },
              hiddenFor,
            )
          : shared
      ) as M;
    }
    const shown = shownView(viewed[i] ?? m, row);
    return verdict.cardWithheld === true
      ? withheldCardAnswer({ ...shown, content: row.content })
      : shown;
  };
  const closedIn = await closedInChat();
  const out = rows.map((m, i) =>
    withoutSourcesRead(
      othersWithoutRunIds(viewOf(m, i), m, viewer.userId, ownerId, closedIn),
    ),
  );
  return { rows: out, verdicts };
}

/** The ids of the sources the viewer's own questions among `rows` were asked with. */
const ownPicksOf = (
  rows: ReadonlyArray<ReaderRow & Plain>,
  viewerId: string,
  ownerId: string | undefined,
): Set<string> => {
  const ids = new Set<string>();
  for (const row of rows) {
    const filters = row.appliedFilters;
    if (!isPlain(filters)) continue;
    if (rowAuthorOf(row, turnOwnerOf(row, ownerId)) !== viewerId) continue;
    for (const list of Object.values(filters)) {
      if (!Array.isArray(list)) continue;
      for (const node of list as unknown[])
        if (isPlain(node) && typeof node.id === 'string') ids.add(node.id);
    }
  }
  return ids;
};

/**
 * `known` for telling which of `picks` the viewer can't open: a placeholder folder they may browse holds nothing to
 * read, so the check of what they may read counts it as closed, but a source picker offers it. The ones counted as
 * closed are asked about once more, as the picker does; one that can't be settled is left as not asked.
 */
const withBrowsable = async (
  known: Readable,
  picks: ReadonlySet<string>,
  ask: (ids: string[]) => Promise<ReadableAnswer>,
): Promise<Readable> => {
  const closed = [...picks].filter(
    (id) => known.asked.has(`i:${id}`) && !known.ids.has(id),
  );
  if (closed.length === 0) return known;
  const answer = await ask(closed).catch(() => undefined);
  const open = closed.filter((id) => answer?.readable.has(id));
  const unsettled = closed.filter((id) => answer?.asked.has(id) !== true);
  return {
    ...known,
    ids: new Set([...known.ids, ...open]),
    asked: new Set(
      [...known.asked].filter(
        (key) => !unsettled.some((id) => key === `i:${id}`),
      ),
    ),
  };
};

const withClosedMarked = <M extends object>(view: M, known: Readable): M => {
  const filters = (view as { appliedFilters?: unknown }).appliedFilters;
  if (!isPlain(filters)) return view;
  const isClosed = (node: unknown): node is Plain =>
    isPlain(node) &&
    typeof node.id === 'string' &&
    known.asked.has(`i:${node.id}`) &&
    !known.ids.has(node.id);
  if (!Object.values(filters).some((l) => Array.isArray(l) && l.some(isClosed)))
    return view;
  return {
    ...view,
    appliedFilters: Object.fromEntries(
      Object.entries(filters).map(([key, list]) => [
        key,
        Array.isArray(list)
          ? list.map((node: unknown) =>
              isClosed(node) ? { ...node, deleted: true } : node,
            )
          : list,
      ]),
    ),
  };
};

/**
 * Another person's row names none of their runs (a reader follows no run of anyone else's) and holds none of the
 * people they filtered by: those are the asker's alone (`appliedFiltersFor`). The viewer's own row stays, with each
 * source it was asked with that `closedIn` says they can't open marked, whether it is there or not (`deleted`): the
 * composer shows it as one that can't be opened. One the check could not settle is not marked.
 */
const othersWithoutRunIds = <M extends object>(
  view: M,
  row: M,
  viewerId: string,
  ownerId: string | undefined,
  closedIn?: Readable,
): M => {
  // A row that names nobody is its sender's turn, as the per-record view reads it.
  const author = rowAuthorOf(row, turnOwnerOf(row, ownerId));
  if (author === viewerId)
    return closedIn === undefined ? view : withClosedMarked(view, closedIn);
  const bare = withoutRunIds(view as unknown as Plain) as unknown as M;
  const filters = (bare as { appliedFilters?: unknown }).appliedFilters;
  if (typeof filters !== 'object' || filters === null) return bare;
  const shown = appliedFiltersFor(filters, author ?? '', viewerId);
  return shown === filters ? bare : { ...bare, appliedFilters: shown };
};

/** `value` without `keys`, when it is a plain object; anything else as it is. */
const withoutKeys = (value: unknown, keys: readonly string[]): unknown =>
  isPlain(value)
    ? Object.fromEntries(
        Object.entries(value).filter(([key]) => !keys.includes(key)),
      )
    : value;

/**
 * A row with none of its writer's run ids: its own `runId`, the one each rating names, and those a kept part names (a
 * job card's `runId` and `parentRunId`, an engine task's `taskId`).
 */
const withoutRunIds = (row: Plain): Plain => {
  const has =
    'runId' in row ||
    (Array.isArray(row.feedback) &&
      row.feedback.some((f) => isPlain(f) && 'runId' in f)) ||
    (Array.isArray(row.parts) &&
      row.parts.some(
        (p) =>
          isPlain(p) && ('runId' in p || 'parentRunId' in p || 'taskId' in p),
      ));
  if (!has) return row;
  const { runId: _r, ...view } = row;
  if (Array.isArray(view.feedback))
    view.feedback = view.feedback.map((entry) => withoutKeys(entry, ['runId']));
  if (Array.isArray(view.parts))
    view.parts = view.parts.map((part) =>
      withoutKeys(part, ['runId', 'parentRunId', 'taskId']),
    );
  return view;
};

/**
 * A row as it leaves the reader check, without the records its run read (`sourcesRead`): the check has used them, and
 * they name what a reader may not open.
 */
const withoutSourcesRead = <M extends object>(row: M): M => {
  if (!('sourcesRead' in row || 'sourcesGiven' in row)) return row;
  const {
    sourcesRead: _read,
    sourcesGiven: _given,
    ...rest
  } = row as M & { sourcesRead?: unknown; sourcesGiven?: unknown };
  return rest as M;
};

/** Rows read, at most, before the first row a read is given, to tell whether an answer there is hidden from its reader. */
const EARLIER_ROWS_MAX = MAX_JUDGED_ROWS;

/**
 * Whose turn a row that names nobody is, in a read with no labels: its sender's (a collaborator's turn as the harness
 * stores it, by `senderId` alone), else the chat owner's.
 */
const turnOwnerOf = (
  row: ReaderRow,
  ownerId: string | undefined,
): string | undefined => idOf(row.senderId) ?? ownerId;

/** An answer, or the error that ended a run, that someone other than the reader asked for. */
const answerOfAnother = (
  row: ReaderRow,
  viewer: Reader,
  ownerId: string | undefined,
): boolean =>
  isLabelledType(row) &&
  rowAuthorOf(row, turnOwnerOf(row, ownerId)) !== viewer.userId;

/** How an answer the per-record view hid stands for the reader: `unchecked` when its check could not run. */
const hiddenByView = (
  view: Plain,
): Extract<Verdict, 'hidden' | 'unchecked'> | undefined => {
  const marker = view.answerHidden;
  if (!isPlain(marker)) return undefined;
  return marker.reason === ANSWER_UNCONFIRMED.reason ? 'unchecked' : 'hidden';
};

/**
 * Why the per-record view hid an answer: what it used is not all known, for good (`ANSWER_UNNAMED`), a source it used
 * was deleted (`ANSWER_DELETED`), or a source.
 */
const reasonOfView = (view: Plain): 'sources' | 'unnamed' | 'deleted' => {
  const marker = view.answerHidden;
  const reason = isPlain(marker) ? marker.reason : undefined;
  if (reason === ANSWER_UNNAMED.reason) return 'unnamed';
  return reason === ANSWER_DELETED.reason ? 'deleted' : 'sources';
};

/** An answer hidden from the reader before the one looked at, and whether that one's own lists may still decide it. */
interface HiddenEarlier {
  verdict: Extract<Verdict, 'hidden' | 'unchecked'>;
  /**
   * A later answer is judged by what it was given (`sourcesGiven`), not by what came before it. Only while every
   * answer hidden so far was hidden for a source: those are what the lists name. One a memory reached is never judged
   * by its lists, which name none (`reachedByMemory`).
   */
  bySource: boolean;
  /** One of them for a memory that nothing names: a later answer has to say itself that none came with the text of it. */
  byMemory?: boolean;
  /** Nothing was hidden so far but what a deleted source emptied (`isEmptied`): another emptied answer reads as it is. */
  emptied?: true;
}

/**
 * A message that holds words no later answer's list names the source of: it quotes an answer, answers a card, or was
 * stored with what its Slack thread says.
 */
const quotesAnswer = (message: ReaderRow): boolean =>
  answersACard(message) ||
  (message.replyTo ?? null) !== null ||
  (typeof message.content === 'string' &&
    (message.content.trimStart().startsWith(QUOTE_HEADER) ||
      opensWithThreadText(message.content)));

/** An answer whose run took in such a message: its row keeps what was added while it was written as parts of itself. */
const tookInQuote = (row: ReaderRow): boolean =>
  Array.isArray(row.parts) &&
  row.parts.some(
    (part) =>
      isPlain(part) &&
      part.type === 'user_input' &&
      quotesAnswer({ ...part, messageType: 'user_query' }),
  );

/**
 * Tells of each row of a chat, in order, whether its turn searched a source of the agent's (or the project's) own that
 * the reader can't open: what its run was given there, no later answer's list names (`sourcesGivenBy`). In any other
 * chat the lists name every pick.
 */
const closedOwnPicks = (
  known: Readable,
  agentChat: boolean,
): ((row: ReaderRow) => boolean) => {
  let questions: ReaderRow[] = [];
  return (row) => {
    if (startsTurn(row as ViewerMessage)) questions = [];
    if (row.messageType === 'user_query') questions.push(row);
    if (!isLabelledType(row)) return false;
    if (!agentChat && !readsAsAgent(row as ViewerMessage)) return false;
    // The question of an answer that opens a page may not be among the rows.
    if (questions.length === 0) return true;
    return [row, ...questions].some((asked) =>
      picksNotNamed(asked as ViewerMessage).some((id) => !known.ids.has(id)),
    );
  };
};

/** Whether the read found that an answer may rest on a memory nothing names. */
const mayRestOnMemory = (known: Readable, id: string | undefined): boolean =>
  (known.memoryDoubts?.get(id ?? '') ?? '') !== '';

/** An answer the reader is not shown, and why. */
interface HiddenAnswer {
  verdict: 'hidden' | 'unchecked';
  reason: string;
  /** Its turn searched a source no later list names (`closedOwnPicks`). */
  ownPicks: boolean;
  /** Hidden for a memory that nothing names (`Readable.memoryDoubts`). */
  byMemory: boolean;
}

/**
 * Whether `row`, from the first hidden answer on, holds something no later answer's list can speak for: an answer
 * hidden for anything but a source, or one that does not say what it was given; a question that quotes an answer, or
 * answers a card, and so holds words no list names the source of.
 */
const leavesUnlisted = (
  row: ReaderRow,
  hidden: HiddenAnswer | undefined,
): boolean => {
  if (row.messageType === 'user_query') return quotesAnswer(row);
  if (!isLabelledType(row)) return false;
  return (
    !listsAllGiven((row as { sourcesGiven?: unknown }).sourcesGiven) ||
    tookInQuote(row) ||
    (hidden !== undefined &&
      (hidden.verdict === 'unchecked' ||
        hidden.ownPicks ||
        hidden.reason === 'unnamed' ||
        agentUsersOnlyOf(row).length > 0))
  );
};

/**
 * How a row that is no answer counts for those after it: a question kept with what another person's thread says as an
 * answer hidden from the reader does, since whatever came after was given those words, also where nothing answered it.
 */
const hiddenThread = (
  known: Readable,
  row: ReaderRow,
): HiddenAnswer | undefined =>
  known.othersThreads?.has(idOf(row._id) ?? '') === true
    ? { verdict: 'hidden', reason: 'unnamed', ownPicks: false, byMemory: false }
    : undefined;

/**
 * `before`, once `row` was looked at too. An answer a deleted source emptied (`isEmptied`) shows nothing and still counts
 * as one hidden: what follows it may repeat it. A later answer that lists all it was given names that source: emptying
 * the answer leaves the record's id in every later list, where a deleted record is excused for the emptied answer alone,
 * and a run given text whose source was not named has no whole list (`readCut`).
 */
const hiddenUpTo = (
  before: HiddenEarlier | undefined,
  row: ReaderRow,
  hidden: HiddenAnswer | undefined,
): HiddenEarlier | undefined => {
  const isOnlyEmptied =
    hidden === undefined && (before === undefined || before.emptied === true);
  if (isOnlyEmptied && isEmptied(row))
    return {
      verdict: 'hidden',
      bySource: before?.bySource !== false,
      emptied: true,
    };
  if (before === undefined && hidden === undefined) return undefined;
  return {
    verdict:
      before?.verdict === 'hidden' || hidden?.verdict === 'hidden'
        ? 'hidden'
        : 'unchecked',
    bySource: before?.bySource !== false && !leavesUnlisted(row, hidden),
    byMemory: before?.byMemory === true || hidden?.byMemory === true,
    ...(isOnlyEmptied && { emptied: true as const }),
  };
};

/**
 * Whether another person's answer after `before` may repeat what is hidden there: always, but where only sources hide it
 * and the answer lists all it was given. `isLimited`: the reader's token is limited to some sources, which also closes an
 * answer that names none.
 */
const mayRepeatHidden = (
  before: HiddenEarlier | undefined,
  row: ReaderRow,
  isLimited: boolean,
): boolean =>
  !(
    before?.bySource === true &&
    (before.byMemory !== true || saysNoneUnnamed(row)) &&
    !isLimited &&
    !tookInQuote(row) &&
    !reachedByMemory(row) &&
    listsAllGiven(row.sourcesGiven)
  );

/** Whether something this read asked the access service got no answer, so what it left unknown may be known later. */
const checkFailedIn = (known: Readable): boolean =>
  (known.unsettled?.size ?? 0) > 0 || (known.publishedUnread?.size ?? 0) > 0;

/**
 * Whether an answer before the first of `rows` in their chat is hidden from the reader by the per-record view: `hidden`,
 * `unchecked` while one could not be checked (or the rows before are too many to read), else undefined. Rows that
 * carry no place in their chat (a page as a response gives it) are placed by their stored ids; rows the store cannot
 * place (new ones) come after every row it holds, and rows of no chat it can name are judged among themselves. Every
 * store read is held to the read's own deadline: one that fails or comes too late leaves it unchecked.
 */
async function hiddenBefore(
  viewer: Reader,
  rows: ReadonlyArray<ReaderRow & Plain>,
  ctx: {
    deps: VisibilityDeps;
    known: Readable;
    ownerId: string | undefined;
    appConfig: AppConfig | undefined;
    sessionId: string | undefined;
    agentKey: string | undefined;
    timeoutMs: number | undefined;
    agentChat: boolean;
  },
): Promise<HiddenEarlier | undefined> {
  const unknown: HiddenEarlier = { verdict: 'unchecked', bySource: false };
  const unread = (): HiddenEarlier => {
    ctx.known.storeUnread = true;
    return unknown;
  };
  const deadline =
    ctx.known.deadline ??
    Date.now() + (ctx.timeoutMs ?? DEFAULT_CHECK_TIMEOUT_MS);
  const placeOf = (row: ReaderRow): number | undefined =>
    typeof row.seq === 'number' ? row.seq : undefined;
  let placed: ReaderRow[] = rows.filter((row) => placeOf(row) !== undefined);
  // Every row that carries no place is placed by its stored id, also beside rows that do (a page as a response gives
  // its own rows without theirs, and the turn edges read with it keep theirs): else the page's own rows would count as
  // rows before it.
  const ids = rows
    .filter((row) => placeOf(row) === undefined)
    .map((row) => idOf(row._id))
    .filter((id): id is string => id !== undefined);
  if (ids.length > 0) {
    try {
      placed = [
        ...placed,
        ...[
          ...(
            await beforeDeadline(deadline, ctx.deps.labels(viewer.orgId, ids))
          ).values(),
        ].filter((row) => placeOf(row) !== undefined),
      ];
    } catch {
      return unread();
    }
  }
  const upTo =
    placed.length === 0
      ? Number.MAX_SAFE_INTEGER
      : Math.min(...placed.map((row) => placeOf(row) as number)) - 1;
  const sessionId =
    ctx.sessionId ??
    [...placed, ...rows]
      .map((row) => idOf(row.sessionId))
      .find((id) => id !== undefined);
  // Rows of no chat the store can name have nothing stored before them: they are judged among themselves.
  if (sessionId === undefined) return undefined;
  let read: ReaderRow[];
  try {
    read = await beforeDeadline(
      deadline,
      ctx.deps.rowsUpTo(viewer.orgId, sessionId, upTo, EARLIER_ROWS_MAX + 1),
    );
  } catch {
    return unread();
  }
  const earlier = read
    .filter(
      (row): row is ReaderRow & { seq: number } =>
        typeof row.seq === 'number' && row.seq <= upTo && row.removedAt == null,
    )
    .sort((a, b) => a.seq - b.seq);
  const cut = earlier.length > EARLIER_ROWS_MAX;
  const judged = cut
    ? earlier.slice(earlier.length - EARLIER_ROWS_MAX)
    : earlier;
  const asksWithThread = (row: ReaderRow): boolean =>
    row.messageType === 'user_query' && quotesAnswer(row);
  if (!judged.some((row) => isLabelledType(row) || asksWithThread(row)))
    return cut ? unknown : undefined;
  let viewed: ReaderRow[];
  try {
    viewed = await ctx.deps.perRecordView(viewer, judged, ctx.ownerId, {
      known: ctx.known,
      timeoutMs: ctx.timeoutMs ?? DEFAULT_CHECK_TIMEOUT_MS,
      // Past the cap, the oldest turn read may have begun before it: what it holds is not known.
      leadUnknown: cut,
      agentKey: ctx.agentKey,
      ...(ctx.appConfig !== undefined && { appConfig: ctx.appConfig }),
    });
  } catch {
    return unread();
  }
  const failed = checkFailedIn(ctx.known);
  let out = cut ? unknown : undefined;
  const ownPicksOf = closedOwnPicks(ctx.known, ctx.agentChat);
  viewed.forEach((view, i) => {
    const row = judged[i];
    if (!row) return;
    const ownPicks = ownPicksOf(row);
    if (!isLabelledType(row)) {
      out = hiddenUpTo(out, row, hiddenThread(ctx.known, row));
      return;
    }
    // Another person's answer given results nothing names the sources of is hidden from the reader as `withoutLabels` hides it.
    const seen = hiddenByView(view as Plain);
    const isUnnamed =
      hasUnnamedResults(row) &&
      answerOfAnother(row, viewer, ctx.ownerId) &&
      !(seen === 'unchecked' && failed);
    const hidden = isUnnamed ? 'hidden' : seen;
    out = hiddenUpTo(
      out,
      row,
      hidden && {
        verdict: hidden,
        reason: isUnnamed ? 'unnamed' : reasonOfView(view as Plain),
        ownPicks,
        byMemory: mayRestOnMemory(ctx.known, idOf(row._id)),
      },
    );
  });
  return out;
}

/**
 * The per-record view's rows as the reader is given them when no answer carries a label (the label rule is off). No
 * label says what an answer's run was given, and every earlier row of its chat went to it as history, so another
 * person's answer is shown only while no answer before it is hidden from the reader: after one that is, it is hidden as
 * built on it (`parent`), or as unchecked while that one could not be checked. Another person's answer whose run was
 * given what earlier turns' tools returned, with no whole list of where that came from, is hidden as its sources are
 * (`hasUnnamedResults`), and hides what follows it the same way. `before` says how the answers before the rows stand. Someone else's answer the per-record view hid says why as the label rule says it (`hiddenRowFor`): sources
 * the reader can't open, which only its asker had and lost. Someone else's failed run says only that it failed, as the
 * label rule says it (`failedRowFor`). The reader's own answers are the per-record view's alone.
 */
function withoutLabels<M extends object>(
  viewer: Reader,
  rows: ReadonlyArray<ReaderRow & Plain>,
  shown: M[],
  verdicts: Map<string, RowVerdict>,
  ctx: {
    ownerId: string | undefined;
    before: HiddenEarlier | undefined;
    /** The chat read is an agent's thread, where another person's failed run hides as any answer does. */
    agentThread: boolean;
    now: number;
    /** The access check gave no answer in this read: what it left unknown says to try again. */
    checkFailed: boolean;
    known: Readable;
    /** The chat is an agent's or a project's. */
    agentChat: boolean;
  },
): M[] {
  let before = ctx.before;
  const ownPicksOf = closedOwnPicks(ctx.known, ctx.agentChat);
  // A token limited to some sources also closes an answer that names none, which no later list tells of.
  const isLimited = knowledgeLimitOf(viewer.userId) !== undefined;
  return shown.map((view, i) => {
    const row = rows[i];
    if (!row) return view;
    const ownPicks = ownPicksOf(row);
    if (!isLabelledType(row)) {
      before = hiddenUpTo(before, row, hiddenThread(ctx.known, row));
      return view;
    }
    const another = answerOfAnother(row, viewer, ctx.ownerId);
    // A hidden answer was lost only by the person whose turn it was.
    const hiddenFor = {
      userId: viewer.userId,
      ownerId: turnOwnerOf(row, ctx.ownerId),
    };
    const id = idOf(row._id);
    const viewed = hiddenByView(view as unknown as Plain);
    let hidden = viewed;
    let reason: ReturnType<typeof reasonOfView> | 'parent' = reasonOfView(
      view as unknown as Plain,
    );
    // Unknown although the check answered: what the answer was given is not all named, and trying again changes nothing.
    if (
      another &&
      viewed !== 'hidden' &&
      !(viewed === 'unchecked' && ctx.checkFailed)
    ) {
      if (hasUnnamedResults(row)) {
        hidden = 'hidden';
        reason = 'unnamed';
      } else if (
        // One that could not be confirmed stays so after an emptied one: what follows it then goes by that.
        ((before?.verdict === 'hidden' && before.emptied !== true) ||
          viewed === undefined) &&
        !(before?.emptied === true && isEmptied(row)) &&
        mayRepeatHidden(before, row, isLimited)
      ) {
        hidden = before?.verdict;
        reason = 'parent';
      }
    }
    let out = view;
    if (another && hidden !== undefined) {
      out = hiddenRowFor(row, { verdict: hidden, reason }, hiddenFor) as M;
      if (id !== undefined && hidden !== viewed)
        verdicts.set(id, {
          verdict: hidden,
          reason,
          validUntil: ctx.now + UNCHECKED_TTL_MS,
          // A row that is not the reader's at all stays so: a reply to it must not learn of it.
          ...(verdicts.get(id)?.absent === true && { absent: true as const }),
        });
    }
    // Why someone else's run failed is theirs alone, however its row would read.
    if (another && row.messageType === 'error' && !ctx.agentThread)
      out = failedRowFor(row) as M;
    // An answer hidden from the reader, whoever asked it, went to every later run as history.
    before = hiddenUpTo(
      before,
      row,
      hidden && {
        verdict: hidden,
        reason,
        ownPicks,
        byMemory: mayRestOnMemory(ctx.known, id),
      },
    );
    return out;
  });
}

/**
 * With no label rule, how the per-record view of their own chat has answers that are quoted on a page without being on
 * it, by id. Each chat they sit in, nearly always the one read, is read once, up to the last of them; one that can't be
 * read, or is not among its rows, is unchecked, so its quote is withheld.
 */
async function quotedByRecord(
  viewer: Reader,
  session: ReaderSession | undefined,
  targets: readonly ReaderRow[],
  ctx: {
    deps: VisibilityDeps;
    known: Readable;
    ownerId: string | undefined;
    timeoutMs: number | undefined;
    now: number;
    /** The chat read is an agent's or a project's. */
    agentChat: boolean;
    /** The per-record view of the chat read. */
    view: (rows: ReaderRow[]) => Promise<ReaderRow[]>;
  },
): Promise<ReadonlyMap<string, RowVerdict>> {
  const out = new Map<string, RowVerdict>();
  const timeoutMs = ctx.timeoutMs ?? DEFAULT_CHECK_TIMEOUT_MS;
  const deadline = ctx.known.deadline ?? Date.now() + timeoutMs;
  const chats = new Map<string, Map<string, number>>();
  for (const { _id, sessionId, seq } of targets) {
    const id = idOf(_id) ?? '';
    out.set(id, perRecordVerdict(ANSWER_UNCONFIRMED));
    const chat = idOf(sessionId);
    if (chat === undefined || typeof seq !== 'number') continue;
    chats.set(
      chat,
      (chats.get(chat) ?? new Map<string, number>()).set(id, seq),
    );
  }
  const viewChat = async (
    chat: string,
    wanted: ReadonlyMap<string, number>,
  ): Promise<void> => {
    const isRead = chat === idOf(session?._id);
    const ownerId = isRead ? ctx.ownerId : undefined;
    const read = await beforeDeadline(
      deadline,
      ctx.deps.rowsUpTo(
        viewer.orgId,
        chat,
        Math.max(...wanted.values()),
        EARLIER_ROWS_MAX + 1,
      ),
    );
    const cut = read.length > EARLIER_ROWS_MAX;
    const rows = [...read]
      .sort((a, b) => Number(a.seq) - Number(b.seq))
      .slice(-EARLIER_ROWS_MAX) as Array<ReaderRow & Plain>;
    const viewed = isRead
      ? await ctx.view(rows)
      : await ctx.deps.perRecordView(viewer, rows, ownerId, {
          known: ctx.known,
          timeoutMs,
          leadUnknown: cut,
        });
    const verdicts = new Map<string, RowVerdict>();
    withoutLabels(viewer, rows, viewed, verdicts, {
      ownerId,
      before: cut ? { verdict: 'unchecked', bySource: false } : undefined,
      agentThread: isRead && session?.agentRoomId != null,
      now: ctx.now,
      checkFailed: checkFailedIn(ctx.known),
      known: ctx.known,
      // Of another chat it is not known, so it is judged as the stricter of the two.
      agentChat: !isRead || ctx.agentChat,
    });
    rows.forEach((row, i) => {
      const id = idOf(row._id) ?? '';
      if (!wanted.has(id)) return;
      const hidden = (viewed[i] as Plain | undefined)?.answerHidden;
      out.set(
        id,
        verdicts.get(id) ??
          (isPlain(hidden)
            ? perRecordVerdict(hidden)
            : {
                verdict: 'visible',
                basis: 'before_labels',
                validUntil: ctx.now + UNCHECKED_TTL_MS,
              }),
      );
    });
  };
  await Promise.all(
    [...chats].map(([chat, wanted]) =>
      viewChat(chat, wanted).catch(() => undefined),
    ),
  );
  return out;
}

/**
 * Whether a row with no stored label was shown to the reader before labels: to its asker, and to someone who could
 * already read the chat when it was written.
 */
const unlabelledShownTo = (
  reader: Reader,
  session: ReaderSession | undefined,
  row: ReaderRow,
  ownerId: string | undefined,
  switchAt: number | undefined,
): boolean => {
  if (versionOf(row) !== LEGACY_LABEL_VER) return false;
  return (
    rowAuthorOf(row, ownerId) === reader.userId ||
    (!unlabelledUnderRules(row, session) &&
      readBeforeSwitch(reader, session, switchAt))
  );
};

/** The reply kinds that quote an answer: an assistant's answer, or a shared copy of one. */
const QUOTES_AN_ANSWER = new Set(['answer', 'shared_answer']);

const replyTargetOf = (row: Plain): string | undefined => {
  const reply = row.replyTo;
  if (
    !isPlain(reply) ||
    typeof reply.kind !== 'string' ||
    !QUOTES_AN_ANSWER.has(reply.kind)
  )
    return undefined;
  if (typeof reply.excerpt !== 'string' || reply.excerpt === '')
    return undefined;
  return idOf(reply.messageId);
};

/**
 * Any row a reply points at (a message, an answer or a copy), whether or not it holds words of it: one that is not the
 * reader's at all is not even named to them.
 */
const quotedRowOf = (row: Plain): string | undefined => {
  const reply = row.replyTo;
  if (!isPlain(reply) || reply.removed === true) return undefined;
  return idOf(reply.messageId);
};

/** The answer or copy a reply points at, with or without words of it. */
const repliedAnswerOf = (row: Plain): string | undefined => {
  const reply = row.replyTo;
  if (
    !isPlain(reply) ||
    typeof reply.kind !== 'string' ||
    !QUOTES_AN_ANSWER.has(reply.kind)
  )
    return undefined;
  return quotedRowOf(row);
};

/** The row a reply names, whether or not it quotes any of its words. */
const namedRowOf = (row: Plain): string | undefined =>
  isPlain(row.replyTo) ? idOf(row.replyTo.messageId) : undefined;

/** An answer a reply quotes, as the reader is judged against it: their verdict now, and the version it is for. */
interface QuotedAnswer {
  verdict: RowVerdict | undefined;
  /** The answer's version now. */
  ver: string | undefined;
  /** How many versions it has had: 1 when it was never written again. */
  versions: number;
  /** The quoted row, of any kind, is not the reader's at all (`RowVerdict.absent`), or could not be read. */
  absent?: true;
}

/** A quoted row nothing is known of. */
const UNREAD_QUOTE: QuotedAnswer = {
  verdict: undefined,
  ver: undefined,
  versions: 0,
};

const replyAgentOf = (row: Plain): string | undefined => {
  const reply = row.replyTo;
  return isPlain(reply) &&
    typeof reply.agentKey === 'string' &&
    reply.agentKey !== ''
    ? reply.agentKey
    : undefined;
};

/**
 * Every answer the rows quote, for the reader: its verdict (those on the page, then the rest read and judged), with the
 * version that verdict is for. Read once for the page; a read that fails leaves every excerpt withheld.
 */
async function replyVerdicts(
  viewer: Reader,
  session: ReaderSession | undefined,
  rows: ReadonlyArray<ReaderRow & Plain>,
  page: ReadonlyMap<string, RowVerdict>,
  opts: VisibleRowsOptions,
  /** With no label rule: how the per-record view has the answers quoted from off the page (`quotedByRecord`). */
  byRecord?: (
    targets: readonly ReaderRow[],
  ) => Promise<ReadonlyMap<string, RowVerdict>>,
): Promise<ReadonlyMap<string, QuotedAnswer>> {
  const out = new Map<string, QuotedAnswer>();
  const ids = [
    ...new Set(
      rows.flatMap((row) => {
        const target = replyTargetOf(row);
        return target === undefined ? [] : [target];
      }),
    ),
  ];
  // Every row a reply names, of any kind: one that is not the reader's at all is quoted to them by no word, nor named.
  const quoted = [
    ...new Set(
      rows.flatMap((row) => {
        const target = namedRowOf(row);
        return target === undefined ? [] : [target];
      }),
    ),
  ];
  if (quoted.length === 0) return out;
  const deps: VisibilityDeps = { ...configured, ...opts.deps };
  let targets: ReadonlyMap<string, ReaderRow>;
  try {
    targets = await deps.labels(viewer.orgId, quoted);
  } catch {
    // Nothing of what is quoted can be told: every excerpt is withheld.
    for (const id of quoted) out.set(id, { ...UNREAD_QUOTE, absent: true });
    return out;
  }
  const absent = new Map<string, RowVerdict>();
  const unpaged = quoted.flatMap((id) => {
    const target = targets.get(id);
    return page.has(id) || target === undefined ? [] : [target];
  });
  const member = asMember(viewer, session, opts.member);
  await markAbsent(
    member,
    depsFor(viewer, deps),
    unpaged,
    new Map(),
    absent,
    opts.ownerId ?? idOf(session?.userId),
    opts.usableAgents,
  );
  // A row from before the reader's view of the chat starts is quoted to them by no word either.
  await markBeforeJoin(
    member,
    depsFor(viewer, deps),
    session,
    unpaged,
    new Map(),
    absent,
    opts.ownerId ?? idOf(session?.userId),
  );
  for (const id of quoted) {
    if (page.get(id)?.absent === true || absent.has(id))
      out.set(id, { ...UNREAD_QUOTE, absent: true });
  }
  // An answer of an agent's thread, replied to in its room, is read there only by who may use the agent (the reply names
  // it): its label need not say so, as the thread's own reads keep it to them. Whoever may not is told nothing of it.
  const here = idOf(session?._id);
  const agentOf = new Map<string, string>();
  for (const row of rows) {
    const target = repliedAnswerOf(row);
    const agent = replyAgentOf(row);
    const replied = target === undefined ? undefined : targets.get(target);
    if (target === undefined || agent === undefined || replied === undefined)
      continue;
    if (idOf(replied.sessionId) !== here) agentOf.set(target, agent);
  }
  const uses = new Map<string, boolean | undefined>();
  // An agent the read was already granted (as `markAbsent` takes it) is usable without asking again.
  const granted = new Set(opts.usableAgents ?? []);
  for (const agent of new Set(agentOf.values())) {
    if (granted.has(agent)) {
      uses.set(agent, true);
      continue;
    }
    uses.set(
      agent,
      await deps
        .canUseAgent(
          viewer,
          agent,
          here === undefined ? undefined : new Set([here]),
        )
        .catch(() => undefined),
    );
  }
  for (const [id, agent] of agentOf) {
    if (uses.get(agent) !== true)
      out.set(id, { ...UNREAD_QUOTE, absent: true });
  }
  const judging = ids.filter((id) => out.get(id)?.absent !== true);
  if (judging.length === 0) return out;
  const missing = judging.flatMap((id) => {
    const target = targets.get(id);
    return page.has(id) || target === undefined ? [] : [target];
  });
  const judged =
    missing.length === 0
      ? new Map<string, RowVerdict>()
      : await visibleRows(viewer, session, missing, {
          ...opts,
          labelsLoaded: true,
        });
  const shown = missing.filter(
    (row) => judged.get(idOf(row._id) ?? '')?.verdict === 'visible',
  );
  const viewed =
    byRecord === undefined || shown.length === 0
      ? undefined
      : await byRecord(shown);
  for (const id of judging) {
    const target = targets.get(id);
    const verdict = page.get(id) ?? viewed?.get(id) ?? judged.get(id);
    out.set(id, {
      verdict,
      ver: target === undefined ? undefined : versionOf(target),
      versions:
        target === undefined
          ? 0
          : 1 + listOf<unknown>(target.labelHistory).length,
      ...(verdict?.absent === true && { absent: true }),
    });
  }
  return out;
}

/**
 * A reply to a row that is not the reader's at all (kept to the users of an agent they can't use, or an agent thread's
 * answer whose agent they can't use) stays, its own words, as a reply to nothing: a line saying "you can't see the
 * quoted answer" would tell them it is there. Any other row is returned as it is.
 */
const withoutAbsentReply = <M>(
  row: M,
  replies: ReadonlyMap<string, QuotedAnswer>,
): M => {
  const r = row as unknown as Plain;
  const quotedRow = quotedRowOf(r);
  if (quotedRow === undefined || replies.get(quotedRow)?.absent !== true)
    return row;
  const { replyTo: _reply, ...unquoted } = r;
  return unquoted as unknown as M;
};

/** With no label rule: a reply quotes nothing of an answer that is hidden from the reader, or not theirs at all. */
const withoutHiddenReply = <M>(
  row: M,
  replies: ReadonlyMap<string, QuotedAnswer>,
): M => {
  const unquoted = withoutAbsentReply(row, replies);
  if (unquoted !== row) return unquoted;
  const r = row as unknown as Plain;
  const verdict = replies.get(replyTargetOf(r) ?? '')?.verdict?.verdict;
  if (verdict !== 'hidden' && verdict !== 'unchecked') return row;
  return {
    ...r,
    replyTo: { ...(r.replyTo as Plain), excerpt: '', withheld: true },
  } as unknown as M;
};

/**
 * A reply keeps the words it quotes only for a reader who may see the answer they come from (S-1.8), and only as text
 * for one it was shared with, as the share shows the answer. An excerpt of a question that opens with a quote holds
 * an answer's words, not the question's, so it is withheld from everyone.
 */
const withCheckedReply = <M>(
  row: M,
  replies: ReadonlyMap<string, QuotedAnswer>,
): M => {
  // Checked first: no other rule may leave a trace of a row that is not the reader's at all.
  const unquoted = withoutAbsentReply(row, replies);
  if (unquoted !== row) return unquoted;
  const r = row as unknown as Plain;
  const reply = r.replyTo;
  // The version the excerpt was copied from is for this check alone.
  const { ver: copiedFrom, ...given } = isPlain(reply) ? reply : {};
  // `changed`: the answer is no longer the version quoted, and the reader may see it now, so the line can say so.
  const withheld = (changed = false, fields: Plain = given): M =>
    ({
      ...r,
      replyTo: {
        ...fields,
        excerpt: '',
        withheld: true,
        ...(changed && { changed: true }),
      },
    }) as unknown as M;
  if (
    isPlain(reply) &&
    !QUOTES_AN_ANSWER.has(String(reply.kind)) &&
    typeof reply.excerpt === 'string' &&
    opensWithOthersWords(reply.excerpt)
  )
    return withheld();
  // A row that is not the reader's at all: none of its words, nor the agent behind it, nor its id or author, which
  // would let them ask about it. The reply stays, its own words.
  const namedRow = namedRowOf(r);
  if (namedRow !== undefined && replies.get(namedRow)?.absent === true) {
    const {
      agentKey: _agent,
      messageId: _id,
      authorUserId: _author,
      ...unnamed
    } = given;
    return quotedRowOf(r) === undefined
      ? ({ ...r, replyTo: unnamed } as unknown as M)
      : withheld(false, unnamed);
  }
  const target = replyTargetOf(r);
  if (target === undefined)
    return copiedFrom === undefined
      ? row
      : ({ ...r, replyTo: given } as unknown as M);
  const quoted = replies.get(target);
  // The excerpt is a copy of one version: a verdict on any other says nothing of it, and a share of a later version
  // never brings it back. A copy stored with no version is taken as of the only version there has been.
  const sameVersion =
    typeof copiedFrom === 'string' && copiedFrom !== ''
      ? copiedFrom === quoted?.ver
      : quoted?.versions === 1;
  if (!sameVersion)
    return withheld(
      quoted?.verdict?.verdict === 'visible' ||
        quoted?.verdict?.verdict === 'consented',
    );
  if (quoted?.verdict?.verdict === 'visible')
    return { ...r, replyTo: given } as unknown as M;
  if (quoted?.verdict?.verdict !== 'consented') return withheld();
  let text: string;
  try {
    text = configured.sharedText(String(given.excerpt));
  } catch {
    text = '';
  }
  return text === ''
    ? withheld()
    : ({
        ...r,
        replyTo: { ...given, excerpt: text },
      } as unknown as M);
};

// ---- quotes ----------------------------------------------------------------------------------------------

const QUOTE_HEADER = 'Quoted excerpt:\n"""\n';

/** Whether a line cut from a question still opens with an excerpt it quotes, or with what its Slack thread says. */
const opensWithOthersWords = (line: string): boolean => {
  const words = line.replace(/\s+/gu, ' ').trimStart();
  return (
    words.startsWith(QUOTE_HEADER.replace(/\s+/gu, ' ').trim()) ||
    opensWithThreadText(words)
  );
};

/**
 * A question that opens with a quoted excerpt of an answer names no answer, so no reader check can say who may
 * read the excerpt: only its author keeps it. Everyone else reads the question alone.
 */
export function withoutQuote<T extends object>(row: T): T {
  const r = row as Plain;
  if (
    (r.messageType !== 'user_query' && r.messageType !== 'note') ||
    typeof r.content !== 'string'
  )
    return row;
  const { quoted, question } = splitQuotedSelection(r.content);
  if (!quoted) return row;
  const view: Plain = { ...r, content: question };
  return view as T;
}

/**
 * A question's text without the excerpt of an answer it opens with: only what follows the last closing mark, as an
 * excerpt can hold the mark itself; a quote that never closes leaves nothing.
 */
export function withoutQuotedExcerpt(text: string): string {
  const { quoted, question } = splitQuotedSelection(text);
  return quoted ? question : text;
}

// ---- history to the model --------------------------------------------------------------------------------

export interface IncludableOptions extends VisibleRowsOptions {
  /** The row this turn's question replies to: another person's answer the sender brought in. */
  replyTargetId?: string;
  /**
   * Whether anyone but the sender reads the answer this history feeds: by default, whether anyone but its owner reads
   * `session`. A private thread's answer, built on its room's rows, is read by its asker alone.
   */
  othersRead?: boolean;
  /**
   * The agents the turn this history feeds is kept to the users of (`agentUsersOnlyOf` of its question). A row kept to
   * any other agent is no part of its history, not even an empty row: the turn would be built on it, and would have to
   * be kept to that agent's users too. Left out, rows are not judged by what they are kept to.
   */
  keptTo?: readonly string[];
  /**
   * `rows` as they were before the history filter (`historyForModel`) emptied any, one for one and in the same order:
   * the sender's own answers a service agent's run wrote go by their label alone (`unemptiedServiceAnswers`), and an old
   * answer is judged by what is stored of it (`oldRowsEveryMemberSaw`). Left out, every row goes as the filter left it.
   */
  unfiltered?: readonly object[];
  /**
   * Which earlier answers and shared copies, by message id, the run may ask for. Where others read the chat, such a one
   * goes whole only when the question replies to it, or when it restricts nobody and every member of the chat is shown
   * it. Any other the sender may be given goes withheld, with its words in a mark beside it (`ON_REQUEST`): the new
   * answer is built on it only if its run asks for them. The rest go as they always did, as all do by default.
   */
  onRequest?: (messageId: string) => boolean;
}

/** Whether a stored answer's label says a service agent's run wrote it: its `direct.agents` names one as `service`. */
const writtenByServiceAgent = (row: ReaderRow | undefined): boolean => {
  const label = (row as Plain | undefined)?.provenance;
  const direct: Plain =
    isPlain(label) && isPlain(label.direct) ? label.direct : {};
  return listOf<unknown>(direct.agents).some(
    (agent) => isPlain(agent) && agent.kind === 'service',
  );
};

/**
 * What a service agent's run read as the agent, by its label: every source it was shown searching as the agent's own
 * identity (`direct.saVrids`). Undefined when no service agent's run wrote the row.
 */
export const readAsServiceAgent = (
  row: ReaderRow | undefined,
): ReadonlySet<string> | undefined => {
  if (!writtenByServiceAgent(row)) return undefined;
  const direct = ((row as Plain).provenance as Plain).direct as Plain;
  return new Set(
    listOf<unknown>(direct.saVrids).filter(
      (id): id is string => typeof id === 'string',
    ),
  );
};

/**
 * Of the rows the history filter (`historyForModel`) emptied, those that go to the sender's model as stored, each by the
 * row the filter left: the sender's own answers a service agent's run wrote whose label the reader check, judged now,
 * let through by itself (`basis: 'label'`), and that the filter, run again without the agent's own knowledge in their
 * turn's questions' filters (`namedByAsker`), leaves whole; and the cards of a turn whose every emptied answer is one of
 * them. Another person's answer goes as stored wherever its label lets the sender see it, as the page shows it to them:
 * what of it reaches the model is decided after (`includableRows`).
 *
 * Such a run reads knowledge and calls tools as the agent's own identity, and what it read goes to the people who can
 * use the agent: its label names the agent, which the check asks the sender may still use, and, checked for each
 * reader, what the asker brought themself (files, attached records, earlier answers). The history filter instead
 * checks every source the turn names as the sender, its question's filters among them, and in an agent's chat those
 * are the agent's knowledge, which the sender may never have been able to open by themself: it emptied the answer as
 * lost when nothing was, and with it the row a card the answer holds is found by, so Allow on that card was refused
 * (`access_lost`). Only the agent's knowledge is left out of the second run: an answer it still empties, for a source
 * the answer itself names (a citation the label may not), a source its asker named with @, or a file on its question,
 * stays emptied. So does one whose label the check did not settle (`unchecked`) or settled as hidden, and every answer
 * of any other run, whose sources were read as the sender.
 */
async function unemptiedServiceAnswers<R extends object>(
  rows: readonly R[],
  unfiltered: readonly object[] | undefined,
  verdicts: ReadonlyMap<string, RowVerdict>,
  stored: ReadonlyMap<string, ReaderRow>,
  reader: Reader,
  ownerId: string | undefined,
  opts: IncludableOptions,
  agentKey: string | undefined,
): Promise<Map<R, R>> {
  const out = new Map<R, R>();
  if (unfiltered?.length !== rows.length) return out;
  const asRows = rows as unknown as Array<ReaderRow & Plain>;
  /** The row as stored, when it is the same row: the filter keeps each row's id and place. */
  const storedAt = (i: number): R | undefined => {
    const before = unfiltered[i] as (ReaderRow & Plain) | undefined;
    const id = idOf(asRows[i]?._id);
    return before !== undefined && id !== undefined && idOf(before._id) === id
      ? (before as unknown as R)
      : undefined;
  };
  const emptied = (row: Plain | undefined): boolean =>
    row?.answerHidden !== undefined && row.answerHidden !== null;
  const answers = asRows.flatMap((row, i) =>
    isLabelledType(row) && emptied(row) ? [i] : [],
  );
  // Whose label, judged now, lets the sender see them by itself.
  const shown = answers.filter((i) => {
    const row = asRows[i] as ReaderRow & Plain;
    const id = idOf(row._id);
    const verdict = id === undefined ? undefined : verdicts.get(id);
    const before = storedAt(i) as ReaderRow | undefined;
    const judged = id === undefined ? undefined : stored.get(id);
    return (
      before !== undefined &&
      judged !== undefined &&
      // The version the check judged (the store's), never an earlier one read under the same id: each write mints one.
      versionOf(before) === versionOf(judged) &&
      verdict?.verdict === 'visible' &&
      verdict.basis === 'label'
    );
  });
  const byLabel = new Set<number>();
  for (const i of shown) {
    const row = asRows[i] as ReaderRow & Plain;
    if (rowAuthorOf(row, ownerId) !== reader.userId)
      out.set(rows[i] as R, storedAt(i) as R);
    else if (writtenByServiceAgent(stored.get(idOf(row._id) ?? '')))
      byLabel.add(i);
  }
  if (byLabel.size === 0) return out;
  const appConfig = opts.appConfig ?? appConfigOf?.();
  if (appConfig === undefined) return out;
  // The same request's access results (`known`): only what the first run could not settle is asked again.
  const withoutQuestionFilters = await historyForModel(
    appConfig,
    viewerOf(reader.userId, reader.orgId),
    unfiltered.map((m) =>
      (m as Plain).messageType === 'user_query'
        ? { ...m, appliedFilters: namedByAsker((m as Plain).appliedFilters) }
        : m,
    ) as ViewerMessage[],
    opts.known,
    // An owner that isn't known leaves a row that names nobody nobody's, never the reader's.
    { agentKey, ownerId: ownerId ?? '' },
  );
  const turns = turnsOf(asRows);
  /** Each turn with an emptied answer: whether every such answer of it goes as stored. */
  const turnGoes = new Map<number, boolean>();
  for (const i of answers) {
    const goes =
      byLabel.has(i) &&
      !emptied(withoutQuestionFilters[i] as Plain | undefined);
    const turn = turns[i] ?? 0;
    turnGoes.set(turn, (turnGoes.get(turn) ?? true) && goes);
    // As that run left it: without its tools' results where the rest of the history goes so.
    if (goes) out.set(rows[i] as R, withoutQuestionFilters[i] as unknown as R);
  }
  asRows.forEach((row, i) => {
    const before = storedAt(i);
    if (
      row.messageType === 'tool_call' &&
      emptied(row) &&
      before !== undefined &&
      turnGoes.get(turns[i] ?? 0) === true
    )
      out.set(rows[i] as R, before);
  });
  return out;
}

/**
 * The row `question` replies to, for `replyTargetId`: the answer or shared copy it quotes, unless that was removed. A
 * reply to a person's message names none: their questions and notes go to the model anyway.
 */
export const repliedRowOf = (question: object): string | undefined => {
  const reply = (question as Plain).replyTo;
  if (!isPlain(reply) || reply.removed === true || reply.kind === 'message')
    return undefined;
  return idOf(reply.messageId);
};

/**
 * The mark on a history row the model is given nothing of. Such a row goes to the AI backend with no `_ref`, `_ver`
 * or `_pub`, so the new answer's label never names it as a parent: a later step that writes words of its own in its
 * place must not make it read as given.
 */
export const WITHHELD = '_withheld';

/**
 * The mark on a sealed history row the sender reads only through someone else's share: an answer shared with them that
 * they could not read whole, or a copy someone else put in the chat. What a run is given of it was never the sender's
 * to send on, so an outbound send's check refuses it whatever the sender agrees to.
 */
export const VIA_SHARE = '_viaShare';

/**
 * The mark on a withheld history row whose words its run may ask for (`IncludableOptions.onRequest`): what the row would
 * have carried had it been given, with its seal. The row holds nothing of it anywhere else, so a reader that does not
 * know the mark gives the model nothing.
 */
export const ON_REQUEST = '_onRequest';

/** What `ON_REQUEST` holds. */
export interface OnRequest {
  content: string;
  /** The question a shared copy carries, which was shared with it. */
  question?: string;
  _ref: string;
  _ver: string;
  _pub: boolean;
  [VIA_SHARE]?: true;
}

/** The newest answers whose words go on request, at most, and the letters they hold together. */
const ON_REQUEST_ANSWERS = 30;
const ON_REQUEST_LETTERS = 200_000;

/** The words a withheld row's run may ask for; undefined for any other row. */
export const onRequestOf = (row: object): OnRequest | undefined => {
  const r = row as Plain;
  return r[WITHHELD] === true && isPlain(r[ON_REQUEST])
    ? (r[ON_REQUEST] as unknown as OnRequest)
    : undefined;
};

/** What `given`, a row as the model would be given it, says and is sealed with; undefined when it gives no words. */
const wordsOf = (given: object): OnRequest | undefined => {
  const r = given as Plain;
  if (
    isWithheld(r) ||
    typeof r._ref !== 'string' ||
    typeof r._ver !== 'string' ||
    typeof r.content !== 'string' ||
    r.content.trim() === ''
  )
    return undefined;
  return {
    content: r.content,
    ...(typeof r.sharedQuestion === 'string' &&
      r.sharedQuestion !== '' && { question: r.sharedQuestion }),
    _ref: r._ref,
    _ver: r._ver,
    _pub: r._pub === true,
    ...(r[VIA_SHARE] === true && { [VIA_SHARE]: true as const }),
  };
};

/** `row`, once sealed, marked as read only through someone else's share (`VIA_SHARE`). */
const viaShare = <R extends object>(row: R): R => {
  const r = row as Plain;
  if (typeof r._ref !== 'string') return row;
  const marked: Plain = { ...r, [VIA_SHARE]: true };
  return marked as R;
};

/**
 * Whether a check withheld `row` from the sender's model: the reader check (`blank`), or the history filter, which
 * empties an answer that used a record the sender can no longer open and leaves its `answerHidden` marker on it.
 */
export const isWithheld = (row: object): boolean => {
  const r = row as Plain;
  return (
    r[WITHHELD] === true ||
    (r.answerHidden !== undefined && r.answerHidden !== null)
  );
};

/** What the model is given in place of a row it may not have: nothing, so no text, length or source of it reaches it. */
const blank = <R extends object>(row: R): R => {
  const { [VIA_SHARE]: _viaShare, ...r } = row as Plain;
  const out: Plain = { ...r, content: '' };
  for (const field of [
    'parts',
    'tools',
    'referenceData',
    'attachments',
    'citations',
    'reasoning',
  ]) {
    if (field in out) out[field] = [];
  }
  // The question a shared copy carries is the answer's, as its text is.
  if ('sharedQuestion' in out) out.sharedQuestion = '';
  delete out._ref;
  delete out._ver;
  delete out._pub;
  out[WITHHELD] = true;
  return out as R;
};

/**
 * The row and version a history row is, for the AI backend to name it as a parent of the new answer. A withheld row
 * stays unsealed: the model is given nothing of it.
 */
export const sealedRef = <R extends object>(row: R, pub = false): R => {
  const r = row as ReaderRow & Plain;
  const id = idOf(r._id);
  if (id === undefined || isWithheld(r)) return row;
  const sealed: Plain = { ...r, _ref: id, _ver: versionOf(r), _pub: pub };
  return sealed as R;
};

/**
 * The rows the sender's model may be given, each marked with its row and version
 * (`_ref`, `_ver`) and whether that version restricts nobody (`_pub`, which an outbound send's check reads), and one
 * they read only through someone else's share with `VIA_SHARE`, which that check reads too.
 * Questions and notes go as they are, another person's without a quoted excerpt. The sender's
 * own answers go while they can still see them, whether or not they reply to them; where others read the chat and
 * `seenByAll` is configured, only while everyone who reads it sees them too, or when the question replies to them. Where others read the chat, an
 * answer from before the rules, whoever asked it, goes as text, and only while every member could read it then or the
 * question replies to it. Another person's answer goes
 * as text only when the sender can see it and either replied to it, or it was shared with them, or it restricts
 * nobody. Every other answer, card or error goes empty, so the model never reads it as an unanswered question.
 * With `opts.onRequest`, where others read the chat, most answers go empty too, their words in a mark beside them.
 */
export async function includableRows<R extends object>(
  sender: Reader,
  session: ReaderSession | undefined,
  rows: R[],
  opts: IncludableOptions = {},
): Promise<R[]> {
  const reader = asMember(sender, session, opts.member ?? true);
  const ownerId = opts.ownerId ?? idOf(session?.userId);
  const asRows = rows as unknown as Array<ReaderRow & Plain>;
  // Judged now, past any stored verdict: the sender's own model reads what they may see at the start of the turn. A
  // source deleted since, or a record whose check could not settle, counts against their own answers as one they
  // lost: shown to them still, given to no model, as the per-record filter (`historyForModel`) leaves it.
  const judged = await judgeRows(reader, session, asRows, {
    ...opts,
    member: true,
    fresh: true,
    forModel: true,
  });
  const { verdicts } = judged;
  // Another person's answers given with their words, and the sender's copies of such: an earlier reply may go with them.
  const repliesGiven = new Set<object>();
  const withReplies = <T extends object>(m: T): T => {
    // One left empty for a source they lost is given nothing.
    if ((m as Plain).content !== '') repliesGiven.add(m);
    return m;
  };
  const storedOf = storedRowsOf(rows, opts.unfiltered);
  const finish = async (given: R[], from: readonly R[]): Promise<R[]> => {
    if (repliesGiven.size === 0) return given;
    const told = await withEarlierReplies(
      reader,
      from.map((row) => storedOf?.get(row) ?? row),
      // One that isn't among them stays as it is.
      given.map((m) => (repliesGiven.has(m) ? m : {})) as R[],
      {
        ownerId,
        known: opts.known,
        appConfig: opts.appConfig,
        timeoutMs: opts.timeoutMs,
        deps: opts.deps,
      },
    );
    return given.map((m, n) => {
      const row = told[n];
      return row === undefined || !repliesGiven.has(m) || row === m
        ? m
        : withoutAskerIds(row, reader.userId);
    });
  };
  // Whether a version restricts nobody is read under either rule: the outbound check reads it either way.
  const tree = judged.judge ?? (await labelTree(reader, session, asRows, opts));
  const memo = new Map<string, boolean>();
  const pubOf = (row: ReaderRow): boolean => {
    const id = idOf(row._id);
    const stored = id === undefined ? undefined : tree.rows.get(id);
    if (!stored || !isLabelledType(row)) return false;
    const ver = versionOf(row);
    return tree.pubAt(stored, ver, ver === versionOf(stored), memo);
  };
  const sealed = <T extends object>(m: T): T =>
    sealedRef(m, pubOf(m as unknown as ReaderRow));
  /** Whether the stored row (never the one passed) is shared with the sender, in the chat this turn is in. */
  const sharedWithSender = (row: ReaderRow): boolean => {
    const id = idOf(row._id);
    const stored = id === undefined ? undefined : tree.rows.get(id);
    return stored !== undefined && tree.covered(stored, versionOf(stored));
  };
  const deps: VisibilityDeps = { ...configured, ...opts.deps };
  // One clock for the pass: an answer and its card are never decided at two times either side of the approval's end.
  const now = deps.now();
  // A row that is not the sender's at all (`RowVerdict.absent`) goes to their model in no form, not even empty: nothing
  // of its turn reaches it. One read with no id that is kept to some agent's users goes only when it is theirs.
  // A row kept to an agent the turn is not kept to stays out of its history (`keptTo`), with the rest of its turn: by
  // the agents stored for it, or given with it when it has no stored label fields.
  const allowed = opts.keptTo === undefined ? undefined : new Set(opts.keptTo);
  const outsideTurn = new Set<string>();
  if (allowed !== undefined) {
    for (const row of asRows) {
      const id = idOf(row._id);
      if (id === undefined) continue;
      const keys = agentUsersOnlyOf(judged.rows.get(id) ?? row);
      if (keys.some((key) => !allowed.has(key))) outsideTurn.add(id);
    }
    for (const row of asRows) {
      const id = idOf(row._id);
      const turn = idOf(row.inReplyTo);
      if (id !== undefined && turn !== undefined && outsideTurn.has(turn))
        outsideTurn.add(id);
    }
  }
  const kept = rows.filter((m) => {
    const row = m as unknown as ReaderRow;
    const id = idOf(row._id);
    if (id === undefined)
      return allowed === undefined
        ? agentUsersOnlyOf(row).length === 0 ||
            rowAuthorOf(row, ownerId) === reader.userId
        : agentUsersOnlyOf(row).every((key) => allowed.has(key)) &&
            (agentUsersOnlyOf(row).length === 0 ||
              rowAuthorOf(row, ownerId) === reader.userId);
    return verdicts.get(id)?.absent !== true && !outsideTurn.has(id);
  });
  // No label rule: the history the sender's own filter built, marked, with another person's answers given as the
  // reader's own view gives them (`withoutLabels`): never one whose run was given results nothing names the sources of,
  // and none after an answer the sender may not read, which went to every later run as history. After one a deleted
  // source emptied, or a question kept with what another person's thread says, only one that lists all it was given.
  if (judged.perRecord) {
    let before = false;
    let emptied: HiddenEarlier | undefined;
    const isLimited = knowledgeLimitOf(reader.userId) !== undefined;
    const given = kept.map((m) => {
      const row = m as unknown as ReaderRow & Plain;
      // What the filter left of a row says less of what its run was given.
      const stored = (storedOf?.get(m) ?? row) as ReaderRow;
      const earlier = emptied;
      emptied = hiddenUpTo(
        earlier,
        stored,
        opts.known && hiddenThread(opts.known, stored),
      );
      const type = row.messageType;
      if (type === 'system' || type === 'feedback') return m;
      if (type === 'user_query' || type === 'note') {
        // Someone else's answer to a card reaches no model but its author's, and their quote goes, as on the
        // label path.
        const own = rowAuthorOf(row, ownerId) === reader.userId;
        if (own) return sealed(m);
        const id = idOf(row._id);
        const card =
          (id !== undefined && verdicts.get(id)?.cardWithheld === true) ||
          answersACard(row);
        return sealed(card ? cardAnswerForModel(m) : withoutQuote(m));
      }
      if (!isLabelledType(row)) return sealed(m);
      const withheld = isWithheld(row);
      const others = answerOfAnother(row, reader, ownerId);
      const isAfterEmptied =
        earlier !== undefined &&
        !(earlier.emptied === true && isEmptied(stored)) &&
        mayRepeatHidden(earlier, stored, isLimited);
      const cut =
        !withheld &&
        others &&
        (before || isAfterEmptied || hasUnnamedResults(row));
      if (withheld || cut) before = true;
      if (cut) return blank(m);
      // As text, never with what its tools were asked and returned: the page shows no more of it.
      if (others) return withReplies(sealed(othersText(m)));
      return addedByAnother(storedOf?.get(m) ?? row, reader.userId)
        ? withReplies(sealed(m))
        : sealed(m);
    });
    return finish(given, kept);
  }
  /** A row read with no id has no stored label: shown before labels to its asker and to readers from then. */
  const idlessVerdict = (row: ReaderRow): RowVerdict | undefined => {
    if (!isLabelledType(row)) return undefined;
    if (!unlabelledShownTo(reader, session, row, ownerId, judged.switchAt)) {
      return undefined;
    }
    const asker = rowAuthorOf(row, ownerId);
    return {
      verdict: 'visible',
      basis: asker === reader.userId ? 'asker' : 'before_labels',
      validUntil: Date.now() + UNCHECKED_TTL_MS,
    };
  };
  const othersReadIt = opts.othersRead ?? othersRead(session);
  const everyMemberSaw = othersReadIt
    ? oldRowsEveryMemberSaw(
        reader,
        session,
        asRows,
        (row) => {
          const id = idOf(row._id);
          return id === undefined ? idlessVerdict(row) : verdicts.get(id);
        },
        judged.switchAt,
        storedRowsOf(rows, opts.unfiltered),
      )
    : new Set<object>();
  const oldCards = othersReadIt
    ? cardsFromBeforeLabels(asRows)
    : new Set<object>();
  const unemptied = await unemptiedServiceAnswers(
    rows,
    opts.unfiltered,
    verdicts,
    judged.rows,
    reader,
    ownerId,
    opts,
    idOf(session?.agentKey),
  );
  const onRequest = new Set<object>();
  if (opts.onRequest !== undefined && othersReadIt) {
    // Whether every member is shown an answer is judged for the newest of them too, whose view may start after it.
    const open = kept.map((m) => m as unknown as ReaderRow).filter(pubOf);
    const all = await visibleRows(everyMemberOf(reader.orgId), session, open, {
      deps: opts.deps,
      ownerId: opts.ownerId,
    });
    for (const m of kept) {
      const row = m as unknown as ReaderRow;
      const id = idOf(row._id);
      if (
        id !== undefined &&
        (row.messageType === 'bot_response' ||
          row.messageType === SHARED_ANSWER) &&
        id !== opts.replyTargetId &&
        all.get(id)?.verdict !== 'visible' &&
        opts.onRequest(id)
      )
        onRequest.add(m);
    }
  }
  // Where others read the chat, an answer one of them can't see goes to the model only when the question replies to it,
  // so a later answer isn't kept from them for what it was never asked about. Its card goes with it. One that restricts
  // nobody is seen by all; the others are asked about as stored, with their labels and shares.
  const leftOut = othersReadIt
    ? await hiddenFromSome(
        reader,
        session,
        kept,
        deps,
        (row) => {
          const id = idOf(row._id);
          if (
            onRequest.has(row) ||
            id === undefined ||
            id === opts.replyTargetId ||
            !isLabelledType(row) ||
            versionOf(row) === LEGACY_LABEL_VER ||
            pubOf(row)
          )
            return false;
          const verdict = verdicts.get(id);
          return rowAuthorOf(row, ownerId) === reader.userId
            ? verdict?.verdict === 'visible'
            : verdict?.verdict === 'consented' || sharedWithSender(row);
        },
        (row) =>
          (judged.rows.get(idOf(row._id) ?? '') as typeof row | undefined) ??
          row,
      )
    : { ids: new Set<string>(), runs: new Set<string>() };
  // An answer that goes on request takes its run's cards with it.
  for (const m of onRequest) {
    const run = runOf(m);
    if (run !== undefined) leftOut.runs.add(run);
  }
  // The sender's own answer their label no longer lets them read goes to their model only when the question replies to
  // it, as one someone else can't see does, and only while what hides it is what it was built on (`askerOnly`); one
  // hidden for a source they lost goes in no case (`askerLost`). Its card goes with it. An answer whose call waits on
  // its card goes only while its label, judged now, lets them read it: approving a card grants no access they have
  // since lost, nor any the check could not confirm, so the call finds no row to carry on and runs nothing.
  const askerOnly = (row: ReaderRow): boolean => {
    const id = idOf(row._id);
    if (id === undefined) return false;
    const verdict = verdicts.get(id);
    if (verdict?.askerLost === true) return true;
    if (verdict?.askerOnly === true && id !== opts.replyTargetId) return true;
    const stored = tree.rows.get(id) ?? row;
    return (
      isLabelledType(row) &&
      rowAuthorOf(row, ownerId) === reader.userId &&
      verdict?.basis !== 'label' &&
      waitsForApproval(stored, now)
    );
  };
  // Beside the rows, the answers their cards follow that the rows do not hold (`cardContextOf`), judged with them.
  const inRows = new Set(asRows.map((row) => idOf(row._id)));
  const askerOnlyRuns = new Set(
    [
      ...kept.map((m) => m as unknown as ReaderRow),
      ...[...verdicts.keys()]
        .filter((id) => !inRows.has(id))
        .map((id) => judged.rows.get(id))
        .filter((row): row is ReaderRow => row !== undefined),
    ]
      .filter((row) => isLabelledType(row) && askerOnly(row))
      .map((row) => runOf(row))
      .filter((run): run is string => run !== undefined),
  );
  // A card that names no run goes with its turn's answers: in a turn where one of them goes to no model (`askerOnly`),
  // neither does the card, wherever in the turn it sits.
  const runlessCards = new Set<object>();
  {
    let cards: object[] = [];
    let withheld = false;
    for (const m of kept) {
      const row = m as unknown as ReaderRow;
      // An answer to a card (`User selections:`, `Tool approval: allow` or `deny`, or one bound to its card) is part of its
      // turn: any other question starts over, its words whatever they are.
      if (row.messageType === 'user_query' && !answersACard(row)) {
        cards = [];
        withheld = false;
      } else if (row.messageType === 'tool_call' && runOf(row) === undefined) {
        if (withheld) runlessCards.add(m);
        else cards.push(m);
      } else if (isLabelledType(row) && (askerOnly(row) || onRequest.has(m))) {
        withheld = true;
        for (const card of cards) runlessCards.add(card);
        cards = [];
      }
    }
  }
  const given = (passed: R): R => {
    // The row as stored, where the history filter emptied it only for sources a service agent's run read as itself.
    const m = unemptied.get(passed) ?? passed;
    const row = passed as unknown as ReaderRow & Plain;
    const id = idOf(row._id);
    const verdict = id === undefined ? idlessVerdict(row) : verdicts.get(id);
    const author = rowAuthorOf(row, ownerId);
    const own = author !== undefined && author === reader.userId;
    const type = row.messageType;
    if (type === 'user_query' || type === 'note') {
      // Someone else's answer to a card reaches no model but its author's, a row read with no id included.
      if (verdict?.cardWithheld === true || (!own && answersACard(row))) {
        return sealed(cardAnswerForModel(m));
      }
      return sealed(own ? m : withoutQuote(m));
    }
    if (type === 'system' || type === 'feedback') return m;
    if (type === SHARED_ANSWER) {
      if (verdict?.verdict !== 'consented' && verdict?.verdict !== 'visible')
        return blank(m);
      // A copy is its sharer's message: anyone else reads it because the sharer put it here.
      const copy = sealed(copyInWords(m));
      return own ? copy : viaShare(copy);
    }
    if (type === 'tool_call') {
      if (!own || verdict?.verdict !== 'visible') return blank(m);
      if (runlessCards.has(passed)) return blank(m);
      const run = runOf(row);
      if (
        run !== undefined &&
        (leftOut.runs.has(run) || askerOnlyRuns.has(run))
      )
        return blank(m);
      // A card from before labels, where others read the chat, goes with its turn's answer. Any other card goes: its
      // questions go to the model on its run's answer, whose seal makes that answer a parent of the new one.
      return oldCards.has(row) && !everyMemberSaw.has(row) ? blank(m) : m;
    }
    if (
      !verdict ||
      verdict.verdict === 'hidden' ||
      verdict.verdict === 'unchecked'
    )
      return blank(m);
    if (id !== undefined && leftOut.ids.has(id)) return blank(m);
    if (askerOnly(row)) return blank(m);
    if (own) {
      if (verdict.verdict !== 'visible') return blank(m);
      if (!othersReadIt || versionOf(row) !== LEGACY_LABEL_VER)
        return addedByAnother(storedOf?.get(passed) ?? row, reader.userId)
          ? withReplies(sealed(m))
          : sealed(m);
      // One's own answer from before labels, where others read the chat, goes as text: their check of the new answer
      // passes such a parent only as text, since the view from before labels never showed them its steps. It goes
      // only while every member could read it then, or when the question replies to it; otherwise nothing of it goes,
      // so it is no parent of the new answer.
      return everyMemberSaw.has(row) ||
        (id !== undefined && id === opts.replyTargetId)
        ? sealed(textOnly(m))
        : blank(m);
    }
    // Shared with them, whether or not they could also read it whole: the text the share shows, and no more. An
    // answer built on it names it as a text parent, which every reader the share covers may see. The text is the
    // stored row's, at the version the share covers: a filter before this one may have emptied the row passed (the
    // per-record view empties an answer whose sources the sender cannot open).
    if (verdict.verdict === 'consented' || sharedWithSender(row)) {
      const stored = id === undefined ? undefined : tree.rows.get(id);
      // A share of a run that waits on its card shows nothing (`readerView`); the label fields hold no mark of its answer.
      const waits =
        stored !== undefined &&
        waitsForApproval(
          {
            parts: stored.parts,
            approvalAnswered: row.approvalAnswered,
          },
          now,
        );
      if (!stored || waits) return blank(m);
      const text = sealed(
        sharedTextOf({ ...m, labelVer: stored.labelVer }, deps, stored),
      );
      // Read whole by its own check, it is the sender's to send as much as the share is.
      return verdict.verdict === 'consented' ? viaShare(text) : text;
    }
    const replied = id !== undefined && id === opts.replyTargetId;
    // One they could read before the rules started: its text. Where others read the chat, as one's own: only while
    // every member could read it then, or when the question replies to it.
    if (verdict.basis === 'before_labels') {
      return othersReadIt &&
        versionOf(row) === LEGACY_LABEL_VER &&
        !everyMemberSaw.has(row) &&
        !replied
        ? blank(m)
        : sealed(othersText(m));
    }
    // Another person's answer that restricts nobody, or the one the sender replied to, or may ask for.
    return replied || onRequest.has(passed) || pubOf(row)
      ? withReplies(sealed(othersText(m)))
      : blank(m);
  };
  if (onRequest.size === 0) return finish(kept.map(given), kept);
  const own = { answers: ON_REQUEST_ANSWERS, letters: ON_REQUEST_LETTERS };
  // What reached the sender through a share has room of its own, however much is newer: what the run sends on is compared
  // with it, as an answer the run is given may repeat it.
  const shared = { answers: Infinity, letters: ON_REQUEST_LETTERS };
  // Newest first: a question is mostly about what was just said.
  const told = [...kept]
    .reverse()
    .map((passed) => {
      const row = given(passed);
      if (!onRequest.has(passed)) return row;
      const words = wordsOf(row);
      const withheld = blank(passed);
      if (words === undefined) return withheld;
      const left = words[VIA_SHARE] === true ? shared : own;
      left.answers -= 1;
      left.letters -= words.content.length + (words.question?.length ?? 0);
      return left.answers < 0 || left.letters < 0
        ? withheld
        : { ...withheld, [ON_REQUEST]: words };
    })
    .reverse();
  return finish(told, kept);
}

/**
 * Each of `rows` as it was stored (`unfiltered`), where that is the same row: the filter keeps each row's id and place.
 * A row that is not in it can't be told as stored. Undefined when `unfiltered` was left out.
 */
const storedRowsOf = (
  rows: readonly object[],
  unfiltered: readonly object[] | undefined,
): ReadonlyMap<object, Plain> | undefined =>
  unfiltered === undefined
    ? undefined
    : new Map(
        unfiltered.length !== rows.length
          ? []
          : rows.flatMap((row, i) => {
              const stored = unfiltered[i] as Plain;
              return idOf(stored._id) === idOf((row as Plain)._id)
                ? [[row, stored] as const]
                : [];
            }),
      );

/**
 * Of `rows`, those `candidate` picks that someone who reads the chat can't see, as `deps.seenByAll` says of each as
 * `stored`, with their runs. None when it can't say: they go as before, and the new answer is kept from whoever can't
 * see them.
 */
async function hiddenFromSome(
  sender: Reader,
  session: ReaderSession | undefined,
  rows: readonly object[],
  deps: VisibilityDeps,
  candidate: (row: ReaderRow & Plain) => boolean,
  stored: (row: ReaderRow & Plain) => ReaderRow & Plain,
): Promise<{ ids: Set<string>; runs: Set<string> }> {
  const out = { ids: new Set<string>(), runs: new Set<string>() };
  const picked = (rows as unknown as Array<ReaderRow & Plain>).filter(
    candidate,
  );
  if (picked.length === 0 || !deps.seenByAll) return out;
  const seen = await deps
    .seenByAll(sender, session, picked.map(stored))
    .catch(() => undefined);
  if (seen === undefined) return out;
  for (const row of picked) {
    const id = idOf(row._id);
    if (id === undefined || seen.has(id)) continue;
    out.ids.add(id);
    const run = runOf(row);
    if (run !== undefined) out.runs.add(run);
  }
  return out;
}

/**
 * The cards among `rows` from before labels. A card carries no label of its own, so its version says nothing: it is from
 * before them when the answer of its run is, or, for a card stamped with no run, the answer after it in its turn; with
 * no such answer, a card with no run is, since every row written under the rules names its run.
 */
function cardsFromBeforeLabels(
  rows: ReadonlyArray<ReaderRow & Plain>,
): Set<object> {
  const versionOfRun = new Map<string, string>();
  for (const row of rows) {
    const runId = runOf(row);
    if (runId !== undefined && isLabelledType(row) && !versionOfRun.has(runId))
      versionOfRun.set(runId, versionOf(row));
  }
  const old = new Set<object>();
  rows.forEach((row, i) => {
    if (row.messageType !== 'tool_call') return;
    const runId = runOf(row);
    if (runId !== undefined) {
      if (versionOfRun.get(runId) === LEGACY_LABEL_VER) old.add(row);
      return;
    }
    for (const next of rows.slice(i + 1)) {
      if (next.messageType === 'user_query') break;
      if (isLabelledType(next)) {
        if (versionOf(next) === LEGACY_LABEL_VER) old.add(row);
        return;
      }
    }
    old.add(row);
  });
  return old;
}

/** Whether a row names a record, a file or an address that a per-record view would check: one a reader who can open nothing cannot read. */
const namesASource = (row: Plain): boolean =>
  ['citations', 'attachments', 'referenceData'].some(
    (field) =>
      Array.isArray(row[field]) && (row[field] as unknown[]).length > 0,
  ) ||
  [row.appliedFilters, row.filters].some(
    (filters) =>
      isPlain(filters) &&
      Object.values(filters).some(
        (list) => Array.isArray(list) && list.length > 0,
      ),
  );

/**
 * Of the rows from before the rules that the sender may see (`verdictOf`), those every member of `session` could read
 * then: each answer, whoever asked it, shown before the rules to the reader that stands for every member
 * (`everyMemberOf`: each way into the chat older than the switch, the answer not written under the rules) whose turn
 * (the question before it in `rows`, and it) names no source, as the per-record view from before the rules would show
 * it to one who can open nothing; and the sender's own cards of a turn whose answer is one (nobody else's card reaches
 * their model). What a row names is read from it as `stored`: the history filter takes sources off a row it leaves the
 * text of. A row `stored` does not hold counts as naming one; without `stored`, each row is read as it is. It reads
 * no record and asks no one.
 */
function oldRowsEveryMemberSaw(
  sender: Reader,
  session: ReaderSession | undefined,
  rows: ReadonlyArray<ReaderRow & Plain>,
  verdictOf: (row: ReaderRow) => RowVerdict | undefined,
  switchAt: number | undefined,
  stored: ReadonlyMap<object, Plain> | undefined,
): Set<object> {
  const names = (row: Plain): boolean => {
    if (stored === undefined) return namesASource(row);
    const kept = stored.get(row);
    return kept === undefined || namesASource(kept);
  };
  const ownerId = idOf(session?.userId);
  const everyone = everyMemberOf(sender.orgId);
  const seen = new Set<object>();
  let question: Plain | undefined;
  let cards: Plain[] = [];
  let answered = false;
  const close = (): void => {
    if (answered) {
      for (const card of cards) if (!names(card)) seen.add(card);
    }
    cards = [];
    answered = false;
  };
  for (const row of rows) {
    if (row.messageType === 'user_query') {
      close();
      question = row;
      continue;
    }
    if (
      versionOf(row) !== LEGACY_LABEL_VER ||
      verdictOf(row)?.verdict !== 'visible'
    )
      continue;
    if (row.messageType === 'tool_call') {
      if (rowAuthorOf(row, ownerId) === sender.userId) cards.push(row);
    } else if (
      isLabelledType(row) &&
      question !== undefined &&
      !names(question) &&
      !names(row) &&
      unlabelledShownTo(everyone, session, row, ownerId, switchAt)
    ) {
      seen.add(row);
      answered = true;
    }
  }
  close();
  return seen;
}

/**
 * Whether anyone but its owner reads the chat: a share row, its project, or the readers of an agent room. A private
 * thread is read with its room's people and by its asker alone.
 */
const othersRead = (session: ReaderSession | undefined): boolean =>
  session !== undefined &&
  idOf(session.parentId) === undefined &&
  (shareRowsOf(session).length > 0 ||
    session.projectVisibility === 'project' ||
    idOf(session.agentRoomId) !== undefined);

/** The rows with their label fields and the closures of their versions (and of `versions`), read without asking anyone's access. */
async function labelTree(
  reader: Reader,
  session: ReaderSession | undefined,
  rows: readonly ReaderRow[],
  opts: VisibleRowsOptions,
  versions: readonly VersionRef[] = [],
): Promise<Judge> {
  const judge = new Judge(
    reader,
    { ...configured, ...opts.deps },
    {
      session,
      ownerId: opts.ownerId,
      labelsLoaded: opts.labelsLoaded,
      chatsRead: opts.chatsRead,
    },
  );
  await judge.prepareLabels(rows, versions);
  return judge;
}

/**
 * Whether `ver` of `row` restricts nobody, its label fields and every version behind it read from
 * the store: what a quote of the row may be marked with. A failed read is no.
 */
export async function pubVersion(
  orgId: string,
  row: ReaderRow,
  ver: string,
  opts: { deps?: Partial<VisibilityDeps>; labelsLoaded?: boolean } = {},
): Promise<boolean> {
  try {
    const id = idOf(row._id);
    const tree = await labelTree(
      { userId: '', orgId },
      undefined,
      [row],
      opts,
      id === undefined ? [] : [{ id, ver }],
    );
    const stored = tree.rows.get(id ?? '');
    return (
      stored !== undefined && tree.pubAt(stored, ver, ver === versionOf(stored))
    );
  } catch {
    return false;
  }
}

/** An answer shared with the sender, as the share shows it to them: its shared text alone. */
const sharedTextOf = <R extends object>(
  row: R,
  deps: Pick<VisibilityDeps, 'sharedText'>,
  /** Where the text comes from, when not the row itself. */
  source: ReaderRow = row,
): R => {
  let text: string;
  try {
    text = deps.sharedText(withoutWaitingLine(source));
  } catch {
    // A share's text that cannot be made gives the model none of the answer, as `consentedView` shows a reader none.
    text = '';
  }
  // What a filter before the check hid of the row is not what the share shows: the share's text is the row now.
  const {
    answerHidden: _answerHidden,
    [WITHHELD]: _withheld,
    ...shown
  } = textOnly(row) as Plain;
  const out: Plain = { ...shown, content: text };
  return out as R;
};

/** Another person's answer as text: their tool output, references and files came with their access. */
const textOnly = <R extends object>(row: R): R => {
  const r = row as Plain;
  const out: Plain = { ...r };
  for (const field of [
    'parts',
    'tools',
    'referenceData',
    'attachments',
    'citations',
    'reasoning',
  ]) {
    if (field in out) out[field] = [];
  }
  return out as R;
};

/** Another person's answer as the sender's model is given it: as text, without the line for its asker alone. */
const othersText = <R extends object>(row: R): R =>
  textOnly(
    typeof (row as Plain).content === 'string'
      ? { ...row, content: withoutWaitingLine(row) }
      : row,
  );
