/**
 * "Continue privately" (SS3, ARCHITECTURE 4.9 "Fork", F11 3.9): a
 * participant copies a shared session into a new one of their own. The copy
 * holds their own turns as they see them, another participant's turn whose
 * label passes for them (P2.5a) as its question and answer, and a stub for
 * every other one (SS2's rule), so the fork never shows more than its owner
 * could already read. Pure, with opaque ids.
 */
import {
  allBehind,
  givenUnnamedWords,
  sourcesOfCopy,
  withoutOlderText,
  type SourcesGiven,
} from './sources-given';
import { createHash } from 'node:crypto';
import { appliedFiltersFor } from '../../../libs/utils/applied-filters';
import { splitQuotedSelection } from '../../../libs/utils/quoted-selection';
import { opensTurnText } from '../../../libs/utils/turn-openers';
import { FOREIGN_TURN_STUB, projectTurns } from './session-audience';
import type { SessionRole } from './session-roles';
import {
  allItRead,
  filesBehindEarlier,
  parseSourcesRead,
} from './sources-read';
import type { StoredAnswer } from './started-actions';
import type { LabelledTurn, TurnLabel } from './turn-labels';
import { PART_AUTHOR_FIELD, saysNobody } from './memory-parts';

/** The messages a turn keeps: its question and its final answer. */
export type ForkMessageType = 'user_query' | 'bot_response';

const TURN_MESSAGE_TYPES: ReadonlySet<string> = new Set<ForkMessageType>([
  'user_query',
  'bot_response',
]);

/** A stored citation in the finalizer's shape, as the fork copies it. */
export interface ForkCitationData {
  content: string;
  chunkIndex: number;
  citationType: string;
  metadata: Record<string, unknown>;
}

/** One citation of a message: the stored citation and how the message used it. */
export interface ForkCitationLink {
  data: ForkCitationData;
  relevanceScore?: number;
  excerpt?: string;
  context?: string;
}

/** What a copied message keeps besides its text and citations. */
export interface ForkedMessageFields {
  contentFormat?: string;
  status?: string;
  confidence?: string;
  followUpQuestions?: unknown[];
  modelInfo?: Record<string, unknown>;
  appliedFilters?: Record<string, unknown>;
  metadata?: Record<string, unknown>;
  /** What its run read, and whether that is all of it. */
  label?: unknown;
  sourcesRead?: unknown;
  /** What the earlier answers the message's run was given used: the copy is judged by them as the message is. */
  sourcesGiven?: SourcesGiven;
  /**
   * It came with what a thread says (`cameWithThreadText`): a stub in its place says so too, since a later answer may
   * repeat it.
   */
  carriedThread?: true;
  /** When the original was said (ms): a copy keeps it, so the parts layer sees the same words, not new ones. */
  createdAt?: number;
}

/** A finished reply, or a message added after it, as a copy of the answer keeps it. */
export interface EarlierPart {
  type: 'text' | 'user_input';
  content: string;
  messageSeq?: number;
  /** `user_input`: who added the message, when the copy's owner did not. */
  askedBy?: string;
  /** `user_input`: its files, only on a message the copy's owner added. */
  attachments?: unknown[];
}

/** A source conversation message as the fork reads it (tool rows, reasoning and the like left behind). */
export interface ForkSourceMessage {
  /** The stored row's id, which its chat's page is asked about (`ShownAnswers`). */
  id?: string;
  messageType: string;
  /** Who sent it (SS2); null: the session's owner. */
  senderId: string | null;
  /** The agent that wrote the answer, where it is not the one whose conversation it is. */
  respondingAgentKey?: string;
  content: string;
  /** The content as the chat's page shows it to its other participants, where that is not `content` itself. */
  othersContent?: string;
  /** Citations whose stored document still exists. */
  citations: ForkCitationLink[];
  fields: ForkedMessageFields;
  /**
   * The replies its run finished before `content`, each followed by the message added next, in order. `othersContent`:
   * the message as anyone but its sender may copy it.
   */
  earlier?: Array<EarlierPart & { othersContent?: string }>;
  /** A durable run's answer: its turn's label (P2.5a); absent: unlabelled. */
  label?: TurnLabel | null;
  /** An answer as it is asked whether it ran an action, which its copy has to tell. Never copied. */
  stored?: StoredAnswer;
  /** Itself a copy: one that names nobody was made before copies kept who said them. */
  copied?: boolean;
  /** A deleted source emptied it, which its copy does not say. */
  emptied?: true;
  /** It is stored with what a thread says (`holdsThreadText`), which only its sender's own copy keeps. */
  holdsThread?: true;
}

export interface ForkedMessage {
  messageType: ForkMessageType;
  content: string;
  citations: ForkCitationLink[];
  fields: ForkedMessageFields;
  /** What the answer's run replied before `content`, where the forker may read it. */
  earlier?: EarlierPart[];
  /** A stub standing for someone else's turn. */
  foreignTurn: boolean;
  /**
   * Copied from someone else's turn whose label passed for the forker
   * (P2.5a): its citations and artifacts are checked with the forker's
   * credential, whoever owns the session. Never stored.
   */
  passed?: boolean;
  /**
   * The forker's own answer that the chat's page hides from them: its citations are all kept, so that the copy hides
   * it for what it cites as the page does. Never stored.
   */
  hidden?: boolean;
}

/**
 * The pair standing for a run of someone else's messages, at the times of the run's first and last: copies keep their
 * original times and a conversation is read in time order, so a stub at the fork's time would move after them.
 */
const stubPair = (
  run: ReadonlyArray<{ message: ForkSourceMessage }>,
): ForkedMessage[] => {
  const at = [
    run[0]?.message.fields.createdAt,
    run.at(-1)?.message.fields.createdAt,
  ];
  const carriedThread = run.some(({ message }) => message.fields.carriedThread);
  return (['user_query', 'bot_response'] as const).map((messageType, i) => {
    const createdAt = at[i];
    return {
      messageType,
      content: FOREIGN_TURN_STUB,
      citations: [],
      fields: {
        ...(createdAt !== undefined && { createdAt }),
        ...(messageType === 'user_query' &&
          carriedThread && { carriedThread: true as const }),
      },
      foreignTurn: true,
    };
  });
};

/**
 * A copied message's fields. The people filter the asker chose (ids and names) stay only with the asker's own
 * copy; a turn of another participant that passes the label check is copied without them, and with its sources as
 * `sourcesOfCopy` keeps them, for the agent that wrote it: `agentKey` is the one whose conversation it is.
 */
function copiedFields(
  message: ForkSourceMessage,
  forkerId: string,
  ownerId: string,
  agentKey: string | null,
): ForkedMessageFields {
  const senderId = message.senderId ?? ownerId;
  const writer = message.respondingAgentKey ?? agentKey;
  const { appliedFilters, sourcesGiven, sourcesRead } = message.fields;
  const sources =
    senderId === forkerId
      ? undefined
      : sourcesOfCopy(
          { sourcesRead, sourcesGiven },
          writer === null ? [] : [writer],
        );
  return {
    ...message.fields,
    ...(appliedFilters !== undefined && {
      appliedFilters: appliedFiltersFor(appliedFilters, senderId, forkerId),
    }),
    ...(sources?.sourcesRead !== undefined && {
      sourcesRead: sources.sourcesRead,
    }),
    ...(sources?.sourcesGiven !== undefined && {
      sourcesGiven: sources.sourcesGiven as SourcesGiven,
    }),
  };
}

/**
 * An answer's earlier replies as the copy keeps them: the forker's own messages whole, another person's as they are
 * given, without their files and with who asked.
 */
function earlierFor(
  message: ForkSourceMessage,
  forkerId: string,
  ownerId: string,
): EarlierPart[] | undefined {
  const sender = message.senderId ?? ownerId;
  return message.earlier?.map(({ othersContent, attachments, ...part }) => ({
    ...part,
    ...(attachments !== undefined &&
      (part.askedBy ?? sender) === forkerId && { attachments }),
    ...(part.type === 'user_input' &&
      sender !== forkerId && {
        content: othersContent ?? '',
        askedBy: part.askedBy ?? sender,
      }),
  }));
}

/** Before an answer's index: what is checked is its earlier replies, not the answer (`foreignAnswers`). */
const EARLIER = 'earlier:';

const earlierOfAnswer = (index: string): string => `${EARLIER}${index}`;

/** The answer a checked id is about, itself or its earlier replies: the chat's page decides both as one. */
export const answerOfChecked = (id: string): string =>
  id.startsWith(EARLIER) ? id.slice(EARLIER.length) : id;

/** `known` with the files the answer's earlier replies came after; undefined when either is not known in full. */
function withEarlierFiles(
  message: ForkSourceMessage,
  known: string[] | undefined,
): string[] | undefined {
  const files = filesBehindEarlier(
    (message.earlier ?? []).filter((part) => part.type === 'user_input'),
  );
  return known === undefined || files === undefined
    ? undefined
    : [...new Set([...known, ...files])];
}

/**
 * `fields` of another person's answer as a copy with its earlier replies (`withEarlier`) keeps them: the copy leaves the
 * files of their messages out, so its list names them, for whoever it is shown to next.
 */
function withFilesBehind(
  fields: ForkedMessageFields,
  message: ForkSourceMessage,
  withEarlier: boolean,
): ForkedMessageFields {
  const recordIds = withEarlier
    ? withEarlierFiles(message, allItRead(message.fields.sourcesRead))
    : undefined;
  const files = new Set(withEarlierFiles(message, []));
  const counted = parseSourcesRead(fields.sourcesRead)?.counted;
  return recordIds === undefined || message.earlier === undefined
    ? fields
    : {
        ...fields,
        sourcesRead: {
          ...(fields.sourcesRead as object),
          recordIds,
          // A file of theirs was read, whatever a count holds too.
          ...(counted !== undefined && {
            counted: counted.filter((id) => !files.has(id)),
          }),
        },
      };
}

/**
 * Other participants' answers whose run replied before its last reply, each with what that run read and was given, and
 * the files of the messages it replied to, as a label to check. An answer whose lists do not name all of it has none, and
 * is copied with its last reply.
 */
export function foreignEarlier(
  messages: readonly ForkSourceMessage[],
  forkerId: string,
  ownerId: string,
): LabelledTurn[] {
  return messages.flatMap((message, index) => {
    const ids =
      message.messageType === 'bot_response' &&
      (message.senderId ?? ownerId) !== forkerId &&
      message.earlier !== undefined
        ? withEarlierFiles(
            message,
            allBehind({ ...message.fields, label: message.label }),
          )
        : undefined;
    return ids === undefined
      ? []
      : [
          {
            id: earlierOfAnswer(String(index)),
            label: {
              complete: true,
              sources: ids.map((recordId) => ({
                kind: 'indexed' as const,
                recordId,
              })),
            },
          },
        ];
  });
}

/**
 * A copied turn keeps who said it for the parts registry only (`metadata.partAuthorId`): the copy is the same part as
 * the original, the fork owner's memory never takes another member's as theirs, and erasing that member reaches it. An
 * older copy that names nobody is noted as nobody's (null): whose words it holds is not known. The fields a reader is
 * judged by (`senderId`, `authorUserId`, `requestedBy`) stay unset, so the forker still reads the copy as a turn of their
 * own conversation.
 */
const recordedAuthor = (fields: ForkedMessageFields): string | undefined => {
  const value = fields.metadata?.[PART_AUTHOR_FIELD];
  return typeof value === 'string' && value !== '' ? value : undefined;
};

function withPartAuthor(
  fields: ForkedMessageFields,
  authorId: string | undefined,
): ForkedMessageFields {
  // An author already recorded (a hand-over) stays: the conversation's owner then is not who said it.
  const saidBy = recordedAuthor(fields) ?? authorId ?? null;
  return {
    ...fields,
    metadata: { ...fields.metadata, [PART_AUTHOR_FIELD]: saidBy },
  };
}

/**
 * Who said a source message; undefined: not known. A copied question's sender can be whoever copied it (`authorUserId`
 * of a card's answer), so only its recorded author says it; a copy that names nobody does not say whose it is.
 */
const saidByOf = (
  message: ForkSourceMessage,
  ownerId: string,
): string | undefined =>
  message.copied === true
    ? message.messageType === 'user_query' || saysNobody(message.fields)
      ? undefined
      : (message.senderId ?? undefined)
    : (message.senderId ?? ownerId);

/**
 * The fork's transcript before its citations and artifacts are checked: the
 * forker's own questions and answers with only the fields a copy keeps, and
 * one stub pair for each run of someone else's messages.
 */
export function forkTranscript(
  messages: readonly ForkSourceMessage[],
  forkerId: string,
  ownerId: string,
  passing: ReadonlySet<string> = new Set(),
  /** The answers the chat's page shows the forker, by index; undefined: not asked. */
  shown?: ReadonlySet<string>,
  /** The agent whose conversation it is. */
  agentKey: string | null = null,
): ForkedMessage[] {
  const answerOf = turnAnswers(messages);
  const own = (message: ForkSourceMessage): boolean =>
    (message.senderId ?? ownerId) === forkerId;
  // The question stays behind with what it picked, and the page judges the answer by both.
  const left = new Set(
    answersToOthers(messages, forkerId, ownerId).filter(
      (index) => shown?.has(index) !== true,
    ),
  );
  const turns = withoutOthersThreads(messages, own)
    .map((message, index) => ({ message, index, answer: answerOf[index] }))
    .filter(({ message }) => TURN_MESSAGE_TYPES.has(message.messageType));
  const isCopied = ({
    message,
    index,
    answer,
  }: (typeof turns)[number]): boolean =>
    own(message) ? !left.has(String(index)) : passing.has(String(answer));
  // An own answer after one the copy holds no more: what it was given of that one's text is told by nothing before it.
  const firstLeft =
    turns.find(
      (turn) =>
        turn.message.messageType === 'bot_response' &&
        (turn.message.emptied === true || !isCopied(turn)),
    )?.index ?? Infinity;
  return projectTurns<(typeof turns)[number], ForkedMessage>(
    turns,
    isCopied,
    ({ message, index, answer }) => ({
      messageType: message.messageType as ForkMessageType,
      // Another person's question goes without the excerpt it quotes: only its author reads that. Their reply to a card
      // goes as the page shows it.
      content:
        own(message) || message.messageType !== 'user_query'
          ? message.content
          : (message.othersContent ??
            splitQuotedSelection(message.content).question),
      citations: message.citations,
      fields: withPartAuthor(
        withFilesBehind(
          index > firstLeft
            ? withoutOlderText(
                copiedFields(message, forkerId, ownerId, agentKey),
              )
            : copiedFields(message, forkerId, ownerId, agentKey),
          message,
          passing.has(earlierOfAnswer(String(answer))),
        ),
        saidByOf(message, ownerId),
      ),
      ...(message.messageType === 'bot_response' &&
        message.earlier !== undefined &&
        (own(message) || passing.has(earlierOfAnswer(String(answer)))) && {
          earlier: earlierFor(message, forkerId, ownerId),
        }),
      foreignTurn: false,
      ...(own(message) ? {} : { passed: true }),
      ...(own(message) &&
      message.messageType === 'bot_response' &&
      shown?.has(String(index)) === false
        ? { hidden: true }
        : {}),
    }),
    stubPair,
  );
}

/**
 * The copy holds none of what a thread says in another person's message: each answer after one says that not all it was
 * given is known.
 */
function withoutOthersThreads(
  messages: readonly ForkSourceMessage[],
  own: (message: ForkSourceMessage) => boolean,
): ForkSourceMessage[] {
  let lost = false;
  return messages.map((message) => {
    lost ||= message.holdsThread === true && !own(message);
    return lost && message.messageType === 'bot_response'
      ? { ...message, fields: givenUnnamedWords(message.fields) }
      : message;
  });
}

/**
 * For each message, the index of its turn's answer (the `bot_response` that
 * closes the turn it belongs to), or -1. A turn is a question and what follows
 * it up to the next question.
 */
export function turnAnswers(messages: readonly ForkSourceMessage[]): number[] {
  const answers = messages.map(() => -1);
  let start = 0;
  messages.forEach((message, index) => {
    if (message.messageType === 'user_query') start = index;
    if (message.messageType === 'bot_response') {
      for (let at = start; at <= index; at += 1) answers[at] = index;
      start = index + 1;
    }
  });
  return answers;
}

/** The forker's own answers, by message index, in a turn another participant's question opened. */
export function answersToOthers(
  messages: readonly ForkSourceMessage[],
  forkerId: string,
  ownerId: string,
): string[] {
  const own = (message: ForkSourceMessage): boolean =>
    (message.senderId ?? ownerId) === forkerId;
  let asked: ForkSourceMessage | undefined;
  return messages.flatMap((message, index) => {
    if (message.messageType === 'user_query' && opensTurnText(message.content))
      asked = message;
    return message.messageType === 'bot_response' &&
      own(message) &&
      asked !== undefined &&
      !own(asked)
      ? [String(index)]
      : [];
  });
}

/** `ids`, as rows' ids, by the index of their message. */
export function indexesOf(
  messages: readonly ForkSourceMessage[],
  ids: ReadonlySet<string>,
): ReadonlySet<string> {
  return new Set(
    messages.flatMap((message, index) =>
      message.id !== undefined && ids.has(message.id) ? [String(index)] : [],
    ),
  );
}

/** Other participants' answers and their labels, by message index (what the fork checks). */
export function foreignAnswers(
  messages: readonly ForkSourceMessage[],
  forkerId: string,
  ownerId: string,
): LabelledTurn[] {
  return messages.flatMap((message, index) =>
    message.messageType === 'bot_response' &&
    (message.senderId ?? ownerId) !== forkerId
      ? [{ id: String(index), label: message.label ?? null }]
      : [],
  );
}

/** The transcript a copied answer keeps: only one that replied before `content`, which is its last reply. */
export const copiedParts = (
  message: Pick<ForkedMessage, 'content' | 'earlier'>,
): { parts?: object[] } =>
  message.earlier === undefined
    ? {}
    : {
        parts: [
          ...message.earlier,
          { type: 'text', content: message.content, isFinal: true },
        ],
      };

/** Names one fork: who copies which session, under which request key. */
export interface ForkKey {
  orgId: string;
  sourceSessionId: string;
  actorId: string;
  requestKey: string;
}

export const SESSION_FORK_KEY_PATTERN = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/;

/** The fork record's id: one per (org, source, forker, request key). */
export const forkRecordId = (key: ForkKey): string =>
  `${key.orgId}:${key.sourceSessionId}:${key.actorId}:${createHash('sha256')
    .update(key.requestKey)
    .digest('hex')
    .slice(0, 32)}`;

export interface ForkCounts {
  messages: number;
  stubs: number;
  citations: number;
  citationsHidden: number;
  artifacts: number;
  artifactsHidden: number;
  files: number;
}

export interface ForkResult {
  sessionId: string;
  fromSessionId: string;
  /** The source stream's last seq the copy accounts for. */
  atSeq: number;
  role: SessionRole;
  counts: ForkCounts;
}

export interface ForkOutcome extends ForkResult {
  replayed: boolean;
}

/** Messages a fork copies at most; a longer conversation is refused, never cut. */
export const SESSION_FORK_MAX_MESSAGES = 5_000;
/** Artifact versions one copy request names (the query service's limit). */
export const SESSION_FORK_ARTIFACT_PAGE = 200;
