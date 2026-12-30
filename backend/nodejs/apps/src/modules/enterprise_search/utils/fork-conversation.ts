import { randomUUID } from 'crypto';
import {
  ConflictError,
  ForbiddenError,
  InternalServerError,
  NotFoundError,
  ServiceUnavailableError,
} from '../../../libs/errors/http.errors';
import { Logger } from '../../../libs/services/logger.service';
import { ProjectService } from '../../projects/services/project.service';
import { CONVERSATION_STATUS } from '../constants/constants';
import {
  givenUnnamedWords,
  namedByLabelAlone,
  parseSourcesGiven,
  sourcesOfCopy,
  recordsBehindText,
  withoutOlderText,
} from '../../agent-harness/domain/sources-given';
import { CopyUncheckedError } from '../../agent-harness/domain/errors';
import { FOREIGN_TURN_STUB } from '../../agent-harness/domain/session-audience';
import { getConversationRepository } from '../../../libs/repositories/conversation';
import type {
  ChatSessionDto,
  EditionRowFilter,
  MessageDto,
  MessageRow,
  NewMessage,
  SessionScope,
} from '../../../libs/repositories/conversation/types';
import type { ConversationRepository } from '../../../libs/repositories/conversation';
import { partsWithoutToolResults } from '../../../libs/repositories/conversation/record-redaction';
import { sessionOf } from '../../../libs/repositories/mongo';
import {
  FORK_TITLE_PREFIX,
  UNTITLED_CHAT,
  shownTitle,
} from '../../../libs/utils/quoted-selection';
import type { Tx } from '../../../libs/repositories/uow';
import {
  IMessage,
  IMessagePart,
  StoredId,
  TurnSession,
} from '../types/conversation.interfaces';
import {
  ArtifactCopier,
  ArtifactCopyMap,
  collectArtifactRefs,
  pointMessageAtCopies,
} from './fork-artifacts';
import { detachCopiedRuns } from './copied-runs';
import {
  actionToldToCopy,
  type ActionJournal,
} from '../../agent-harness/application/started-actions';
import {
  withFailedTries,
  withToldAction,
  type StoredAnswer,
  type ToldAction,
} from '../../agent-harness/domain/started-actions';
import {
  gaveNothing,
  messageActor,
  newReadable,
  othersFiltersFor,
  othersReferencesFor,
  readingAgentsOf,
  referenceIdsOf,
  sourceIdsOf,
  turnLabelMayLack,
  type CopiedMemories,
  withMemoryWord,
  withoutOthersSteps,
} from './viewer-redaction';
import type { SourcesForCopier } from '../../agent-harness/ports/session-forks';
import { SESSION_FORK_MAX_MESSAGES } from '../../agent-harness/domain/session-forks';
import { conversationExtensions } from '../services/conversation/conversation-extensions';
import { appliedFiltersFor } from '../../../libs/utils/applied-filters';
import {
  cameWithThreadText,
  holdsThreadText,
} from '../../../libs/utils/thread-text';
import {
  PART_AUTHOR_FIELD,
  PART_MESSAGE_TYPES,
  saysNobody,
} from '../../agent-harness/domain/memory-parts';
import {
  harnessVersionOf,
  pinForkExecutor,
} from '../../../libs/repositories/agent-harness/session-fields';
import { appendMessages, asTurnSession } from './utils';
import type { CallerIdentity } from '../../../libs/types/caller-identity';

import {
  answersACard,
  DEFAULT_CHECK_TIMEOUT_MS,
  idOf as idOfValue,
  readerView,
  rowAuthorOf,
  unlabelledAnswers,
  visibilityDeps,
  visibleRows,
  withEarlierReplies,
  withheldCardAnswer,
  withoutQuote,
  type ReaderRow,
} from '../services/conversation/privacy/visibility';

const logger = Logger.getInstance({ service: 'ForkConversation' });

export const FORK_TITLE_MAX_LENGTH = 200;
export { FORK_TITLE_PREFIX };
export const FORK_COPY_BATCH_SIZE = 200;

const MESSAGE_COPY_OMIT = new Set([
  '_id',
  '__v',
  'id',
  'sessionId',
  'orgId',
  'seq',
  // `createdAt` is kept: a copy is the same words said at the same time, so the parts layer gives it the same key.
  'updatedAt',
  'feedback',
  'authorUserId',
  // set by a store that projects per row; the copy is the caller's own
  'detailsHidden',
  // A share is for the chat it was made in.
  'consent',
]);

export function buildForkTitle(
  originalTitle?: string | null,
  ordinal = 1,
): string {
  const base = (shownTitle(originalTitle) ?? '').trim() || UNTITLED_CHAT;
  const suffix = ordinal > 1 ? ` (${ordinal})` : '';
  return (
    `${FORK_TITLE_PREFIX}${base}`.slice(
      0,
      FORK_TITLE_MAX_LENGTH - suffix.length,
    ) + suffix
  );
}

/**
 * "Fork of X", then "Fork of X (2)", "(3)" and so on, the first number no
 * other live fork of this chat uses, so two forks of one chat can be told
 * apart in the list. Never fails the fork: without the list it is "Fork of X".
 */
export async function forkTitleFor(
  source: Pick<ChatSessionDto, '_id' | 'title' | 'agentKey'>,
  userId: string,
  orgId: string,
  repo: ConversationRepository = getConversationRepository(),
): Promise<string> {
  try {
    const scope: SessionScope = source.agentKey
      ? { kind: 'agent', agentKey: source.agentKey }
      : { kind: 'chat' };
    const earlier = await repo.listForksOf(scope, source._id, {
      orgId,
      userId,
    });
    const taken = new Set(earlier.map((fork) => fork.title));
    let ordinal = 1;
    while (
      ordinal <= earlier.length &&
      taken.has(buildForkTitle(source.title, ordinal))
    ) {
      ordinal += 1;
    }
    return buildForkTitle(source.title, ordinal);
  } catch (error) {
    logger.warn('Could not number a fork', {
      conversationId: source._id,
      error: error instanceof Error ? error.message : String(error),
    });
    return buildForkTitle(source.title);
  }
}

export function stripMessageForCopy(
  message: Record<string, unknown>,
): IMessage {
  const copy: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(message)) {
    if (MESSAGE_COPY_OMIT.has(key)) {
      continue;
    }
    copy[key] = value;
  }
  return copy as unknown as IMessage;
}

const EXPIRED_APPROVAL_PREVIEW = 'The approval request expired.';

/**
 * A tool call still waiting for approval in the original can only be answered
 * there: Python ties the pending approval to its conversation and ignores an
 * answer sent from another one. In the copy it is settled as expired, the way
 * the original would settle it once the window ran out, so the fork shows a
 * receipt instead of a card that does nothing. Parts are never mutated.
 */
export function expirePendingApprovals(
  parts: IMessagePart[] | undefined,
): IMessagePart[] | undefined {
  if (!Array.isArray(parts)) {
    return parts;
  }
  const settled = parts.map((part) => {
    // Persisted parts are Mixed: an element is not guaranteed to be an object.
    const candidate: unknown = part;
    if (typeof candidate !== 'object' || candidate === null) {
      return part;
    }
    const nested = expirePendingApprovals(part.parts);
    const pending =
      part.type === 'tool_call' &&
      part.status === 'awaiting_approval' &&
      !part.approvalAnswer;
    if (!pending && nested === part.parts) {
      return part;
    }
    return {
      ...part,
      ...(pending && {
        status: 'blocked' as const,
        approvalAnswer: 'expired' as const,
        resultPreview: part.resultPreview ?? EXPIRED_APPROVAL_PREVIEW,
      }),
      ...(nested && { parts: nested }),
    };
  });
  return settled.every((part, i) => part === parts[i]) ? parts : settled;
}

/**
 * A collaborator's turn (SS2) as the fork keeps it: the stub "continue
 * privately" writes. Their answer ran with their access, and the fork's own
 * runs see its whole history, so the copy must not carry what the owner's
 * runs in the original saw only as a stub.
 */
export function stubCollaboratorTurn(
  message: IMessage,
  forkerId: string,
): IMessage {
  // Persisted rows are read lean: a missing sender may be stored as null.
  const sender: unknown = message.senderId;
  if (sender === undefined || sender === null || idText(sender) === forkerId) {
    return message;
  }
  return {
    ...foreignStub(message.messageType),
    // A later answer of the chat may repeat what the question came with.
    ...(cameWithThreadText(message) && { carriedThread: true as const }),
  } as unknown as IMessage;
}

/** What a copy keeps in place of another person's row its owner is not shown. */
const foreignStub = (messageType: string): Record<string, unknown> => ({
  messageType,
  content: FOREIGN_TURN_STUB,
  contentFormat: 'MARKDOWN',
  citations: [],
  foreignTurn: true,
});

/**
 * The copy of a message holds the people filter only when the forker is who sent it: the ids and names the
 * sender chose are theirs (the rule a viewer is shown, `appliedFiltersFor`). `owner` is the source's initiator.
 */
export function withPeopleOfSenderOnly(
  message: IMessage,
  owner: string,
  forkerId: string,
): IMessage {
  if (message.appliedFilters === undefined) return message;
  const kept = appliedFiltersFor(
    message.appliedFilters,
    messageActor(message, owner),
    forkerId,
  );
  return kept === message.appliedFilters
    ? message
    : { ...message, appliedFilters: kept };
}

/**
 * Other people's rows as `copier` may keep them in a chat of their own: the sources each was asked with as the page
 * shows them to the copier (`viewSources`, `othersFiltersFor`), and its files as the page names them: with the label
 * rule, those of a chat are its members'; without it, only those the copier can open, and what a question refers to
 * likewise. Once copied the rows are the
 * copier's, and no later read would cut them. A check that can't be made opens no source.
 */
async function withSourcesFor<R extends object>(
  copier: { userId: string; orgId: string },
  rows: R[],
): Promise<R[]> {
  if (rows.length === 0) return rows;
  const viewed = await conversationExtensions().views.viewSources(
    rows,
    copier,
    () => '',
    rows,
  );
  // Every caller puts these back by position: with one missing, a row would go uncut.
  if (viewed.length !== rows.length)
    throw new InternalServerError('The conversation could not be copied');
  const filtersOf = (row: R): object | undefined =>
    (row as { appliedFilters?: object | null }).appliedFilters ?? undefined;
  const filesAreMembers = await visibilityDeps()
    .labelRule(copier.orgId)
    .catch(() => false);
  /** The files of a row that are checked. */
  const filesOf = (row: R): Array<{ recordId?: string } | null> | undefined =>
    filesAreMembers
      ? undefined
      : ((row as { attachments?: Array<{ recordId?: string } | null> | null })
          .attachments ?? undefined);
  /** What a question refers to, checked as its files are. An answer's references are decided with the answer. */
  const referencesOf = (row: R): Array<object | null> | undefined => {
    const { messageType, referenceData } = row as {
      messageType?: string;
      referenceData?: Array<object | null> | null;
    };
    return filesAreMembers ||
      (messageType !== 'user_query' && messageType !== 'note')
      ? undefined
      : (referenceData ?? undefined);
  };
  const ids = [
    ...new Set(
      viewed.flatMap((row) => [
        ...referenceIdsOf(referencesOf(row) ?? []),
        ...sourceIdsOf(filtersOf(row)),
        ...(filesOf(row) ?? []).flatMap((file) => file?.recordId ?? []),
      ]),
    ),
  ];
  const { readable } =
    ids.length === 0
      ? { readable: new Set<string>() }
      : await visibilityDeps().readable(copier, ids, DEFAULT_CHECK_TIMEOUT_MS);
  const opens = (id?: string): boolean => id !== undefined && readable.has(id);
  return viewed.map((row) => {
    const filters = filtersOf(row);
    const files = filesOf(row);
    const references = referencesOf(row);
    return {
      ...row,
      ...(filters && {
        appliedFilters: othersFiltersFor(filters, '', copier.userId, opens),
      }),
      ...(files && { attachments: files.filter((f) => opens(f?.recordId)) }),
      ...(references && {
        referenceData: othersReferencesFor(references, opens),
      }),
    };
  });
}

/** `withSourcesFor` for the turns of other people that "continue privately" copies. */
export const sourcesForCopier: SourcesForCopier = async (copier, messages) => {
  const rows = await withSourcesFor(
    copier,
    messages.map(({ messageType, content, fields }, i) => ({
      // The view finds a row as stored by its id, which a copied message has none of.
      _id: String(i),
      messageType,
      content,
      appliedFilters: fields.appliedFilters,
    })),
  );
  return messages.map((message, i) => ({
    ...message,
    content: rows[i]?.content ?? '',
    ...(message.fields.appliedFilters !== undefined && {
      fields: { ...message.fields, appliedFilters: rows[i]?.appliedFilters },
    }),
  }));
};

/** A stored id as text: a string as is, an ObjectId as its hex. */
const idText = (id: { toString(): string }): string => id.toString();

function withExpiredApprovals(message: IMessage): IMessage {
  return Array.isArray(message.parts)
    ? { ...message, parts: expirePendingApprovals(message.parts) }
    : message;
}

/** The rows whose author is who wrote them (`rowAuthorOf`); every other row is whoever asked for it. */
const WRITTEN_ROWS = new Set(['user_query', 'note']);

/**
 * The copy of a row that is `authorId`'s own keeps them as its author. The server reads a row with no author as the
 * chat owner's, which the copier is; a client matching a card's answer to the person it was put to reads only the
 * stored author, so an answer copied without one answers no card and the card opens again.
 *
 * Another person's row keeps its sources as `sourcesOfCopy` does: judged as its new owner's answer, and shown only while
 * the service agent its run read as can open what it read.
 */
function withOwnAuthor(
  message: IMessage,
  authorId: string | undefined,
  source: ReaderRow,
  /** The agent whose chat the original is in. */
  agentKey: string | undefined,
): IMessage {
  if (authorId === undefined) {
    const { sourcesRead, sourcesGiven } = sourcesOfCopy(
      message,
      readingAgentsOf(message, agentKey),
    );
    return {
      ...message,
      ...(sourcesRead != null && {
        sourcesRead: sourcesRead as IMessage['sourcesRead'],
      }),
      ...(sourcesGiven != null && {
        sourcesGiven: sourcesGiven as IMessage['sourcesGiven'],
      }),
    };
  }
  // A question that is a former owner's, or an older copy's that says nobody's, reads as the owner's without an author
  // too, and naming one would claim its words.
  const saidBy = message.metadata?.partAuthorId ?? saidByOf(source, authorId);
  return WRITTEN_ROWS.has(message.messageType) &&
    (saidBy === authorId || answersACard(message))
    ? { ...message, authorUserId: authorId }
    : message;
}

/**
 * The copy of a turn keeps who said it, for the memory parts registry only (`metadata.partAuthorId`): the fields a
 * reader is judged by name the copier or nobody. An author already recorded (a hand-over, a copy of a copy) stays. Null:
 * who said it is not known, so the copy is nobody's.
 */
function withPartAuthor(
  message: IMessage,
  saidBy: string | undefined,
): IMessage {
  if (
    message.metadata?.partAuthorId != null ||
    !PART_MESSAGE_TYPES.includes(message.messageType)
  )
    return message;
  return {
    ...message,
    metadata: { ...message.metadata, [PART_AUTHOR_FIELD]: saidBy ?? null },
  };
}

/**
 * Who said a row that is copied on, for `withPartAuthor`; undefined: not known. A row that names nobody is the owner's,
 * unless it is a copy itself: one made before copies kept who said them does not say whose words it holds. A copied
 * question's own author can be whoever copied it, so only its note (`metadata.partAuthorId`, which callers read first)
 * says it.
 */
export const saidByOf = (
  row: ReaderRow,
  ownerId: string | undefined,
): string | undefined => {
  const copied = (row as { copied?: unknown }).copied === true;
  if (copied && (row.messageType === 'user_query' || saysNobody(row)))
    return undefined;
  return rowAuthorOf(
    row,
    idOfValue(row.senderId) ?? (copied ? undefined : ownerId),
  );
};

/** The forker's own row: theirs by its author or asker, and, for a turn named only by `senderId`, by its sender. */
const isForkersOwn = (
  row: ReaderRow,
  ownerId: string,
  userId: string,
): boolean => {
  const forker = idOfValue(userId);
  return (
    rowAuthorOf(row, ownerId) === forker &&
    rowAuthorOf(row, idOfValue(row.senderId) ?? ownerId) === forker
  );
};

/** What the copy of a stored row has to tell of an action its answer ran; undefined for any other row. */
const toldOfRow = async (
  row: { _id?: unknown; messageType?: unknown },
  failures: Parameters<typeof withFailedTries>[1],
  orgId: string,
  runJournal: ActionJournal<Tx> | undefined,
  tx: Tx | undefined,
): Promise<ToldAction | undefined> =>
  row.messageType === 'bot_response' || row.messageType === 'error'
    ? actionToldToCopy(
        runJournal,
        orgId,
        withFailedTries(
          row as unknown as StoredAnswer & { _id: unknown },
          failures,
        ),
        tx,
      )
    : undefined;

export interface ForkSessionFields {
  sessionType: 'chat' | 'agent';
  agentKey?: string;
  /** Set only after the caller was confirmed to still have access to it. */
  projectId?: string;
}

export interface ForkChatSessionResult {
  conversation: TurnSession;
  messageCount: number;
}

/**
 * The source's project, or undefined when the caller can no longer see it: a
 * fork must not put a new chat into a project the caller lost access to. An
 * agent chat's fork never goes in a project: agent chats can't be in one.
 */
export async function resolveForkProjectId(
  source: {
    projectId?: { toString(): string } | null;
    sessionType?: 'chat' | 'agent';
  },
  orgId: string,
  userId: string,
): Promise<string | undefined> {
  if (!source.projectId || source.sessionType === 'agent') {
    return undefined;
  }
  // A stored chat holds a driver id, a repository row a string.
  const projectId = source.projectId.toString();
  try {
    await ProjectService.assertAccess(orgId, userId, projectId, 'viewer');
    return projectId;
  } catch (error) {
    if (error instanceof NotFoundError || error instanceof ForbiddenError) {
      return undefined;
    }
    throw error;
  }
}

/** The messages of a thread up to and including `lastSeq`, a batch at a time, oldest first. */
export async function* messagesUpTo(
  sessionId: string,
  orgId: string,
  lastSeq: number,
  tx?: Tx,
  repo: ConversationRepository = getConversationRepository(),
): AsyncGenerator<MessageRow[]> {
  for (let skip = 0; ; skip += FORK_COPY_BATCH_SIZE) {
    const rows = await repo.listMessages(
      sessionId,
      { orgId, skip, limit: FORK_COPY_BATCH_SIZE, withLabels: true },
      tx,
    );
    const kept = rows.filter((r) => r.dto.seq <= lastSeq);
    if (kept.length > 0) {
      yield kept;
    }
    if (rows.length < FORK_COPY_BATCH_SIZE || kept.length < rows.length) {
      return;
    }
  }
}

/**
 * Gives the fork its own copy of every artifact the copied messages show.
 * An artifact that is gone or no longer readable is left as it is: its card
 * could not be opened from the original either. Any other failure aborts the
 * fork, because carrying on would leave the fork editing the original's
 * artifact.
 */
async function copyForkArtifacts(
  copyArtifacts: ArtifactCopier,
  source: { _id: StoredId; orgId: StoredId },
  lastSeq: number,
  forkId: string,
  rowFilter: EditionRowFilter,
): Promise<ArtifactCopyMap> {
  // Only the owner's own turns: a collaborator's artifacts are never copied (SS2).
  const refs = collectArtifactRefs(
    await getConversationRepository().listArtifactMarkerContents(
      String(source._id),
      String(source.orgId),
      lastSeq,
      rowFilter,
    ),
  );
  if (refs.length === 0) {
    return new ArtifactCopyMap([]);
  }

  const outcome = await copyArtifacts(forkId, refs);
  const broken = outcome.failed.filter((f) => f.reason === 'error');
  if (broken.length > 0) {
    throw new InternalServerError(
      `Could not copy ${String(broken.length)} artifact(s) into the fork`,
    );
  }
  return new ArtifactCopyMap(outcome.copies);
}

/** A copied message's citation link as the id it names; persisted links are Mixed, so it may name none. */
function citationIdOf(link: unknown): string | null {
  if (link === null || typeof link !== 'object') return null;
  const id: unknown = (link as { citationId?: unknown }).citationId;
  return id === undefined || id === null ? null : idText(id);
}

/** Deleted records a fork's copied citations name (already redacted), and whether a copied row may still hold their text. */
interface ForkDeletedRecords {
  records: Set<string>;
  /** A row with no `sourcesRead` was copied with tool results before any deleted record was seen. */
  unknownCopied: boolean;
  /** The records behind the text of rows copied with their tool results on an earlier page (`recordsBehindText`). */
  readCopied: Set<string>;
}

const MARKED_CHANGED =
  'A record this chat cites was deleted while the chat was being copied. Try again.';

/**
 * Each message's citations pointed at new citation documents of the fork's
 * own: erasing either conversation deletes the citation documents its
 * messages name, so a shared one would vanish from the other. A citation
 * whose document is already gone is dropped, as "continue privately" does.
 *
 * A copied citation a redaction already marked is not found again by the deleted-record sweep, so the copied rows
 * lose the tool results the redaction removed from the original (`redactRecordText`'s rule): a row that cites or
 * read the record, or names it in its label, and a row with no `sourcesRead`. The original's rows may have been read
 * before the redaction reached them. A row with no `sourcesRead` copied on an earlier page cannot be cleared here, so the fork fails.
 */
async function withCopiedCitations(
  messages: IMessage[],
  orgId: string,
  tx: Tx | undefined,
  repo: ConversationRepository,
  deleted: ForkDeletedRecords,
): Promise<IMessage[]> {
  const ids = [
    ...new Set(
      messages.flatMap((message) =>
        (message.citations ?? []).flatMap((link) => {
          const id = citationIdOf(link);
          return id === null ? [] : [id];
        }),
      ),
    ),
  ];
  const stored = ids.length === 0 ? [] : await repo.getCitations(ids, orgId);
  const marked = new Set<string>();
  for (const c of stored) {
    const m = c.metadata as
      { recordDeleted?: unknown; recordId?: unknown } | undefined;
    if (m?.recordDeleted !== true) continue;
    marked.add(idText(c._id));
    if (typeof m.recordId === 'string') deleted.records.add(m.recordId);
  }
  // A row on an earlier page was copied with its tool results: its text can no longer be cleared here.
  if (
    (deleted.records.size > 0 && deleted.unknownCopied) ||
    [...deleted.records].some((r) => deleted.readCopied.has(r))
  ) {
    throw new ConflictError(MARKED_CHANGED);
  }
  const cleared = messages.map((message) => {
    // A stored row may hold null where the type says absent.
    const unknownReads = (message.sourcesRead ?? null) === null;
    const read = [...recordsBehindText(message), ...namedByLabelAlone(message)];
    const clear =
      (message.citations ?? []).some((link) => {
        const id = citationIdOf(link);
        return id !== null && marked.has(id);
      }) ||
      read.some((r) => deleted.records.has(r)) ||
      (unknownReads && deleted.records.size > 0);
    const parts = partsWithoutToolResults(message.parts);
    if (parts === null) return message;
    if (clear) return { ...message, parts: parts as IMessage['parts'] };
    if (unknownReads) deleted.unknownCopied = true;
    for (const r of read) deleted.readCopied.add(r);
    return message;
  });
  if (stored.length === 0) return cleared;
  const created = await repo.createCitations(
    stored.map(({ content, chunkIndex, citationType, metadata }) => ({
      content,
      chunkIndex,
      citationType,
      metadata,
    })),
    tx,
  );
  // createCitations answers in the order it was given.
  const copyOf = new Map(
    stored.flatMap((source, i) => {
      const copy = created[i];
      return copy === undefined ? [] : [[source._id, copy._id] as const];
    }),
  );
  return cleared.map((message) =>
    Array.isArray(message.citations) && message.citations.length > 0
      ? {
          ...message,
          citations: message.citations.flatMap((link) => {
            const id = citationIdOf(link);
            const copy = id === null ? undefined : copyOf.get(id);
            return copy === undefined
              ? []
              : [{ ...link, citationId: copy as never }];
          }),
        }
      : message,
  );
}

/** Artifacts copied for a fork before its chat is written. */
export interface ForkArtifacts {
  forkId: string;
  copies: ArtifactCopyMap;
}

/**
 * Copies the artifacts a fork will show, filed under `forkId`, before the
 * fork's chat is written. Call it outside any MongoDB transaction: every
 * version is uploaded again, so it can outlive MongoDB's 60-second transaction
 * limit, and `withTransaction` reruns its callback on a transient error, which
 * would copy everything a second time.
 */
export async function copyArtifactsForFork(
  source: TurnSession,
  messageId: string,
  forkId: string,
  copyArtifacts: ArtifactCopier,
  /** As `copySessionUpToMessage`'s: only the rows the fork will hold lend it artifacts. */
  rowFilter: EditionRowFilter = {},
): Promise<ForkArtifacts> {
  const forkPoint = await getConversationRepository().findMessage(
    String(source._id),
    String(source.orgId),
    messageId,
    undefined,
    rowFilter,
  );
  if (!forkPoint) {
    throw new NotFoundError('Message not found');
  }
  const copies = await copyForkArtifacts(
    copyArtifacts,
    source,
    forkPoint.seq,
    forkId,
    rowFilter,
  );
  return { forkId, copies };
}

/** Rows with the label fields a copy keeps (`provenance`, `labelHistory`), which no ordinary read returns. */
async function withLabelFields(
  rows: MessageRow[],
  orgId: string,
  repo: ConversationRepository,
): Promise<Array<Record<string, unknown>>> {
  const labels = await repo.listMessageLabels(
    orgId,
    rows.map((r) => r.dto._id),
  );
  return rows.map(({ dto }) => {
    const label = labels.get(dto._id);
    return {
      ...dto,
      ...(label?.provenance != null && { provenance: label.provenance }),
      ...(label?.labelHistory !== undefined && {
        labelHistory: label.labelHistory,
      }),
    };
  });
}

/**
 * Copy a chat session and every message up to `messageId` (inclusive) into a
 * new session owned by `userId`. The source is left unchanged. Share state is
 * not copied — the fork is private to the caller. The copy depends on nothing
 * of the original's: its messages name none of the original's runs
 * (`copied`), its citations are its own documents, a collaborator's turn is a
 * stub, and a durable original gives a durable fork with a clean workspace.
 * Messages are copied in batches so a long thread is never held in memory
 * whole. Without a
 * transaction, a failed copy removes what it already wrote.
 *
 * With `artifacts` (from `copyArtifactsForFork`), the fork is created under
 * the id they were filed under and its messages point at them, so editing in
 * one chat never changes the other.
 */
export async function copySessionUpToMessage(
  source: TurnSession,
  messageId: string,
  userId: string,
  orgId: string,
  fields: ForkSessionFields,
  tx?: Tx | null,
  artifacts?: ForkArtifacts,
  /** Narrows the rows copied, for a source whose readers do not all see every row. */
  rowFilter: EditionRowFilter = {},
  /** The forker's request, which checks of what they may use (an agent behind an answer) call out as. */
  identity?: CallerIdentity,
  /** Says whether a copied answer's run acted: the copy names no run. */
  runJournal?: ActionJournal<Tx>,
): Promise<ForkChatSessionResult> {
  const repo = getConversationRepository();
  const unit = tx ?? undefined;
  const sourceId = String(source._id);
  const forkPoint = await repo.findMessage(
    sourceId,
    orgId,
    messageId,
    unit,
    rowFilter,
  );
  if (!forkPoint) {
    throw new NotFoundError('Message not found');
  }

  // Counted before the session exists because its metadata is written once, at
  // creation, and the "forked from here" line is placed by this count.
  const copiedCount = await repo.countMessages(sourceId, orgId, {
    rowFilter,
    maxSeq: forkPoint.seq,
  });

  const conversation = await repo.createSession(
    {
      ...(artifacts && { id: artifacts.forkId }),
      orgId,
      userId,
      initiator: userId,
      title: await forkTitleFor(
        { _id: sourceId, title: source.title, agentKey: source.agentKey },
        userId,
        orgId,
      ),
      lastActivityAt: Date.now(),
      status: CONVERSATION_STATUS.COMPLETE,
      modelInfo: source.modelInfo,
      sessionType: fields.sessionType,
      ...(fields.sessionType === 'agent' && {
        agentKey: fields.agentKey ?? source.agentKey,
        conversationSource: 'agent_chat' as const,
      }),
      ...(fields.projectId && {
        projectId: fields.projectId,
        projectVisibility: 'private' as const,
      }),
      metadata: {
        forkedFromConversationId: sourceId,
        forkedFromMessageId: messageId,
        forkedMessageCount: copiedCount,
      },
      copyOf: sourceId,
    },
    unit,
  );
  const forkId = conversation._id;
  // The fork keeps the original's executor; its first durable run imports the copied messages.
  await pinForkExecutor(
    forkId,
    orgId,
    await harnessVersionOf(sourceId, String(source.orgId), unit),
    unit,
  );
  const copies = artifacts?.copies ?? new ArtifactCopyMap([]);

  let messageCount = 0;
  const answered = new QuestionsWithAnswers(
    idOfValue(source.initiator) ?? idOfValue(source.userId),
    userId,
  );
  const ownerId = idOfValue(source.initiator) ?? idOfValue(source.userId) ?? '';
  const deleted: ForkDeletedRecords = {
    records: new Set(),
    unknownCopied: false,
    readCopied: new Set<string>(),
  };
  const told = new Map<string, ToldAction | undefined>();
  const threads = new RowsLeftOut();
  const append = async (kept: object[]): Promise<void> => {
    const rows = threads.toldBy(kept);
    if (rows.length === 0) return;
    const copied = rows.map((row) =>
      pointMessageAtCopies(
        withExpiredApprovals(
          withPeopleOfSenderOnly(
            stubCollaboratorTurn(
              withPartAuthor(
                withOwnAuthor(
                  detachCopiedRuns(
                    withToldAction(
                      stripMessageForCopy(
                        row as unknown as Record<string, unknown>,
                      ),
                      told.get(String((row as ReaderRow)._id)),
                    ),
                  ),
                  isForkersOwn(row as ReaderRow, ownerId, userId)
                    ? userId
                    : undefined,
                  row as ReaderRow,
                  source.agentKey,
                ),
                saidByOf(row as ReaderRow, ownerId || undefined),
              ),
              userId,
            ),
            ownerId,
            userId,
          ),
        ),
        copies,
      ),
    );
    await appendMessages(
      forkId,
      orgId,
      await withCopiedCitations(copied, orgId, unit, repo, deleted),
      unit,
    );
    messageCount += rows.length;
  };
  const memories: CopiedMemories = {};
  try {
    let afterSeq: number | undefined;
    for (;;) {
      const page = await repo.listMessages(
        sourceId,
        {
          orgId,
          afterSeq,
          maxSeq: forkPoint.seq,
          limit: FORK_COPY_BATCH_SIZE,
          rowFilter,
          // What its run read, and whether that is all of it, holds for the copy too.
          withLabels: true,
        },
        unit,
      );
      if (page.length === 0) {
        break;
      }
      threads.read(page.map(({ dto }) => dto));
      // Each copy keeps its answer's label; the append binds it to the copy's own version and text.
      const batch = await withMemoryWord(
        orgId,
        await withLabelFields(page, orgId, repo),
        memories,
      ).catch((error: unknown) => {
        throw error instanceof CopyUncheckedError
          ? new ServiceUnavailableError(FORK_UNCHECKED)
          : error;
      });
      const seen = await forkerMaySee(
        source,
        forkId,
        batch,
        userId,
        orgId,
        identity,
      );
      // One at a time: they share the transaction. By the stored row, whose steps another person's copy leaves out.
      for (const { stored } of seen)
        told.set(
          String(stored._id),
          await toldOfRow(
            stored,
            source.conversationErrors,
            orgId,
            runJournal,
            unit,
          ),
        );
      const kept = answered.take(seen);
      await append(kept);
      afterSeq = page[page.length - 1]?.dto.seq;
    }
    await append(answered.end());
  } catch (error) {
    // Without a transaction (a standalone MongoDB) nothing rolls back: the fork never existed to any reader, so it goes.
    if (!unit || (unit.store === 'mongo' && !sessionOf(unit))) {
      await repo.discardSession(forkId, orgId);
    }
    throw error;
  }

  return { conversation: asTurnSession(conversation), messageCount };
}

export interface ForkOrigin {
  conversationId: string;
  messageId: string;
  /** The original chat's title; null when the viewer cannot open it (deleted, archived, not theirs). */
  title: string | null;
  /** This chat's copy of the fork point: the "forked from here" line goes after it. Absent on forks made before it was recorded. */
  atMessageId?: string;
}

const metaOf = (
  session: Pick<ChatSessionDto, 'metadata'>,
): Record<string, unknown> =>
  session.metadata instanceof Map
    ? Object.fromEntries(session.metadata)
    : (session.metadata ?? {});

/**
 * Where a fork was copied from, for the viewer of the fork. The original's
 * title is returned only when the viewer owns it, so a chat shared with
 * someone never names a chat that was not shared. Never throws: the origin is
 * decoration, and opening the chat must not depend on it.
 */
export async function resolveForkOrigin(
  session: Pick<ChatSessionDto, '_id' | 'orgId' | 'metadata' | 'agentKey'>,
  userId: string,
  repo: ConversationRepository = getConversationRepository(),
): Promise<ForkOrigin | undefined> {
  const meta = metaOf(session);
  const conversationId = meta.forkedFromConversationId;
  const messageId = meta.forkedFromMessageId;
  if (typeof conversationId !== 'string' || typeof messageId !== 'string') {
    return undefined;
  }
  try {
    const scope: SessionScope = session.agentKey
      ? { kind: 'agent', agentKey: session.agentKey }
      : { kind: 'chat' };
    const original = await repo.findOwned(scope, conversationId, {
      orgId: session.orgId,
      userId,
    });
    const copied = Number(meta.forkedMessageCount);
    const [atRow] =
      Number.isInteger(copied) && copied > 0
        ? await repo.listMessages(session._id, {
            orgId: session.orgId,
            skip: copied - 1,
            limit: 1,
          })
        : [];
    return {
      conversationId,
      messageId,
      title:
        original && !original.isArchived
          ? (shownTitle(original.title) ?? '')
          : null,
      ...(atRow && { atMessageId: atRow.dto._id }),
    };
  } catch (error) {
    logger.warn('Could not resolve where a fork was copied from', {
      conversationId: session._id,
      error: error instanceof Error ? error.message : String(error),
    });
    return undefined;
  }
}

export interface ForkChild {
  conversationId: string;
  title: string;
  /** The message of this chat the fork was made at; the link goes after it. */
  fromMessageId: string;
}

/**
 * The viewer's own forks of a chat, so the original can link to them. Only the
 * viewer's own chats are listed: a fork someone else made of a shared chat is
 * theirs and is never named here. Never throws, like `resolveForkOrigin`.
 */
export async function resolveForks(
  session: Pick<ChatSessionDto, '_id' | 'orgId' | 'agentKey'>,
  userId: string,
  repo: ConversationRepository = getConversationRepository(),
): Promise<ForkChild[]> {
  try {
    const scope: SessionScope = session.agentKey
      ? { kind: 'agent', agentKey: session.agentKey }
      : { kind: 'chat' };
    const forks = await repo.listForksOf(scope, session._id, {
      orgId: session.orgId,
      userId,
    });
    return forks.flatMap((fork) => {
      const fromMessageId = metaOf(fork).forkedFromMessageId;
      return typeof fromMessageId === 'string'
        ? [
            {
              conversationId: fork._id,
              title: shownTitle(fork.title) ?? '',
              fromMessageId,
            },
          ]
        : [];
    });
  } catch (error) {
    logger.warn('Could not list the forks of a conversation', {
      conversationId: session._id,
      error: error instanceof Error ? error.message : String(error),
    });
    return [];
  }
}

const FORK_UNCHECKED = new CopyUncheckedError().message;

/**
 * The rows of a batch the forker may take into a chat of their own: what they may see whole now. An
 * answer they see only because it was shared with them, or not at all, and a shared copy, stay behind: a share is for
 * the chat it was made in. So does an answer that reached them only through such a share (one built on a shared
 * answer's text): the rows are judged as the fork will read them, so the fork holds no answer that would only hide
 * there. So does another person's answer from before labels that they read through the view they had of the chat then:
 * that view is for the chat it was shared in. Another person's question keeps its words but not an
 * answer it quotes.
 */
/** Another person's rows a fork leaves behind when they come from before labels: an answer, an error and a card. */
const LEFT_BEHIND_BEFORE_LABELS = new Set([
  'bot_response',
  'error',
  'tool_call',
]);

async function forkerMaySee<R extends object>(
  source: TurnSession,
  forkId: string,
  batch: R[],
  userId: string,
  orgId: string,
  identity?: CallerIdentity,
): Promise<Array<ForkRow<R>>> {
  // Without the forker's identity an agent behind their own answer cannot be checked, and the answer would stay behind.
  const known = newReadable();
  const verdicts = await visibleRows(
    { userId, orgId, member: true, ...(identity && { identity }) },
    source,
    batch,
    { member: true, fresh: true, chatsRead: [forkId], known },
  );
  const ownerId = idOfValue(source.initiator) ?? idOfValue(source.userId) ?? '';
  const kept = batch.flatMap((row): Array<ForkRow<R>> => {
    const r = row as unknown as ReaderRow;
    const judged = verdicts.get(String(r._id));
    const mine = rowAuthorOf(r, ownerId) === idOfValue(userId);
    if (
      judged === undefined ||
      (!mine &&
        judged.basis === 'before_labels' &&
        LEFT_BEHIND_BEFORE_LABELS.has(String(r.messageType))) ||
      r.messageType === 'shared_answer'
    ) {
      return [];
    }
    if (judged.verdict !== 'visible') {
      if (judged.agentLost !== true) return [];
      // The forker's own answer goes, hidden there as here: it shows again once the agent can open what it read.
      if (isForkersOwn(r, ownerId, userId)) return [{ stored: r, view: row }];
      // A copy is for good: neither a gap nor the answer is written for one that could not be checked. Where the answer
      // itself can't say all it was given, trying again changes nothing: it stays behind.
      if (
        judged.verdict === 'unchecked' &&
        parseSourcesGiven(r.sourcesGiven)?.tooMany !== true
      )
        throw new ServiceUnavailableError(FORK_UNCHECKED);
      return [];
    }
    // A collaborator's turn the harness stored names them by `senderId` alone: theirs, as the reader check reads it.
    // Only the forker's own row goes as it is.
    if (isForkersOwn(r, ownerId, userId)) return [{ stored: r, view: row }];
    // Another person's answer to a card goes as the forker read it: that it was answered, never with what. Their
    // run's steps are theirs: the fork is the forker's own chat, so no later read would cut them.
    return [
      {
        stored: r,
        view: withoutOthersSteps(
          {
            ...((judged.cardWithheld === true || answersACard(r)
              ? withheldCardAnswer(withoutExcerpts(row))
              : withoutExcerpts(row)) as Record<string, unknown>),
          },
          r.messageType as string | undefined,
          r,
        ) as unknown as R,
      },
    ];
  });
  // What another person's run answered before its last reply goes where the forker may read it, with who asked for it.
  const replied = await withEarlierReplies(
    { userId, orgId },
    kept.map((row) => row.stored),
    kept.map((row) => row.view),
    { ownerId, known },
  );
  const repliedOf = new Map(kept.map((row, i) => [row, replied[i]]));
  const theirs = kept.filter(
    ({ stored }) => !isForkersOwn(stored, ownerId, userId),
  );
  const views = await withSourcesFor(
    { userId, orgId },
    theirs.map((row) => repliedOf.get(row) ?? row.view),
  );
  const viewOf = new Map(theirs.map((row, i) => [row, views[i]]));
  return kept.map((row) => ({
    ...row,
    view: viewOf.get(row) ?? repliedOf.get(row) ?? row.view,
  }));
}

/** Another person's row as a copy holds it: their own words alone, with nothing they quoted or replied to. */
const withoutExcerpts = <R extends object>(row: R): R => {
  const { replyTo: _reply, ...own } = withoutQuote(row) as Record<
    string,
    unknown
  >;
  return own as R;
};

/** A row a fork copies: as stored, and as it goes into the fork. */
interface ForkRow<R extends object = object> {
  stored: ReaderRow;
  view: R;
}

/**
 * Another person's question goes into a fork only with an answer of its turn: the fork is the forker's own chat, and a
 * question alone there reads as one they asked and were never answered. The rows after it wait until its turn's answer
 * is copied, and go in their order; the next question that opens a turn, or the
 * end of the copy, leaves it behind, and the rest of what waited goes on.
 */
class QuestionsWithAnswers {
  private waiting: ReaderRow | undefined;
  private held: ForkRow[] = [];

  constructor(
    private readonly ownerId: string | undefined,
    private readonly userId: string,
  ) {}

  /** The rows of `rows` that go now, in order, as they go into the fork. */
  take(rows: readonly ForkRow[]): object[] {
    const out: object[] = [];
    for (const row of rows) {
      const r = row.stored;
      if (this.waiting !== undefined) {
        if (opensTurn(r)) {
          out.push(...this.end());
        } else if (this.answersTurn(r)) {
          out.push(...this.held.map((h) => h.view), row.view);
          this.held = [];
          this.waiting = undefined;
          continue;
        } else {
          this.held.push(row);
          continue;
        }
      }
      if (opensTurn(r) && rowAuthorOf(r, this.ownerId) !== this.userId) {
        this.waiting = r;
        this.held = [row];
        continue;
      }
      out.push(row.view);
    }
    return out;
  }

  /**
   * An answer or failure of the waiting question's turn: one that names no question, or names it or a row that waits
   * with it (a run carried on by an answer to its card names that answer).
   */
  private answersTurn(row: ReaderRow): boolean {
    if (row.messageType !== 'bot_response' && row.messageType !== 'error')
      return false;
    const named = idOfValue(row.inReplyTo);
    if (named === undefined) return true;
    return this.held.some((h) => String(h.stored._id) === named);
  }

  /** What still waits, without the question no answer of its turn came for. */
  end(): object[] {
    const rest = this.held
      .filter((h) => h.stored !== this.waiting)
      .map((h) => h.view);
    this.held = [];
    this.waiting = undefined;
    return rest;
  }
}

/**
 * A row that came with what its thread says and is left out of a copy: the next row that is copied tells it in its
 * place, since a later answer may repeat it. Where the copy loses the words themselves, every answer copied after them
 * says that not all it was given is known. So does every answer copied after one left out whose text it was given
 * (`withoutOlderText`). A stub in a row's place leaves nothing out: a Compare branch is read by its owner alone.
 */
class RowsLeftOut {
  private readonly seqOf = new Map<string, number>();
  private open: number[] = [];
  /** The rows that hold the words, as stored, until one is copied with them. */
  private readonly words = new Set<number>();
  /** The answers no copy was made of so far, in order; one that gave a later run nothing is not among them. */
  private readonly answers = new Set<number>();

  /** The source's rows, in order, before any of them is copied. */
  read(rows: readonly MessageDto[]): void {
    for (const row of rows) {
      this.seqOf.set(row._id, row.seq);
      if (cameWithThreadText(row)) this.open.push(row.seq);
      if (holdsThreadText(row)) this.words.add(row.seq);
      if (isAnswerRow(row) && !gaveNothing(row)) this.answers.add(row.seq);
    }
  }

  /** The rows copied now, in order, each with what those left out before it leave it to tell. */
  toldBy(
    rows: readonly object[],
    /** The row one was copied from. */
    from: (row: object, i: number) => unknown = (row) =>
      (row as { _id?: unknown })._id,
  ): object[] {
    return rows.map((row, i) => {
      const seq = this.seqOf.get(String(from(row, i)));
      if (seq === undefined) return row;
      const reached = this.open.some((at) => at <= seq);
      this.open = this.open.filter((at) => at > seq);
      if (holdsThreadText(row)) this.words.delete(seq);
      const told = reached ? { ...row, carriedThread: true as const } : row;
      this.answers.delete(seq);
      if (!isAnswerRow(row)) return told;
      const [firstLeft = Infinity] = this.answers;
      const answer = firstLeft < seq ? withoutOlderText(told) : told;
      return [...this.words].some((at) => at <= seq)
        ? givenUnnamedWords(answer)
        : answer;
    });
  }
}

const isAnswerRow = (row: object): boolean => {
  const { messageType } = row as { messageType?: unknown };
  return messageType === 'bot_response' || messageType === 'error';
};

/** A question that opens a turn: not the app's answer to a card, which carries one on. */
const opensTurn = (row: ReaderRow): boolean =>
  row.messageType === 'user_query' && !answersACard(row);

/**
 * `authorId`: the person the row is the own of, who stays its author in the copy (`withOwnAuthor`); `saidBy`: whose it
 * is; `told`: whether its answer ran an action.
 */
const copyOf = (
  row: MessageRow,
  authorId: string | undefined,
  saidBy: string | undefined,
  told: ToldAction | undefined,
): NewMessage => {
  const copy = withPartAuthor(
    withOwnAuthor(
      withExpiredApprovals(
        withToldAction(
          stripMessageForCopy(row.dto as unknown as Record<string, unknown>),
          told,
        ),
      ),
      authorId,
      row.dto,
      undefined,
    ),
    saidBy,
  );
  // A row that does not say whose it is reads as the chat owner's unless it is marked as a copy (`registrationOf`).
  return (PART_MESSAGE_TYPES.includes(copy.messageType) &&
  copy.metadata?.partAuthorId == null
    ? { ...copy, copied: true }
    : copy) as unknown as NewMessage;
};

/** Whose a row of the caller's chat is, as its Compare branch copies it and a question is asked again. */
export const compareAskerOf = (
  dto: ReaderRow,
  ownerId: string | undefined,
): string | undefined =>
  // A collaborator's turn the harness stored names them by `senderId` alone: theirs, as the reader check reads it.
  rowAuthorOf(dto, idOfValue(dto.senderId) ?? ownerId);

/**
 * `row` with its run's label as one that is not whole where the steps of the row it stands for used what that does not
 * name: the copy may have lost them. What the label names still counts.
 */
const withShortLabel = (
  row: MessageRow,
  stored: object | undefined,
): MessageRow => {
  if (stored !== undefined && !turnLabelMayLack(stored)) return row;
  const { label, ...dto } = row.dto as typeof row.dto & { label?: object };
  const short = label ? { ...dto, label: { ...label, complete: false } } : dto;
  return { ...row, dto: short as typeof row.dto };
};

/**
 * The rows of a page as Compare copies them. They keep the run they name, whose journal answers for them there as well;
 * the failed tries, and the steps of another person's answer, stay behind. `thread`: the rows as stored, where `rows` are
 * made of them. What stands for an answer the caller is not shown names no step and no run, so its stored row is asked.
 */
const copiesFor = (
  from: ChatSessionDto,
  rows: readonly MessageRow[],
  copy: (row: MessageRow, told: ToldAction | undefined) => NewMessage,
  thread?: readonly MessageRow[],
): Promise<NewMessage[]> =>
  Promise.all(
    rows.map(async (row, i) => {
      const standsIn =
        (row.dto as { foreignTurn?: unknown }).foreignTurn === true;
      const stored = (standsIn ? thread?.[i]?.dto : undefined) ?? {
        ...row.dto,
        runId: null,
      };
      return copy(
        row,
        await toldOfRow(
          stored,
          from.conversationErrors,
          from.orgId,
          undefined,
          undefined,
        ),
      );
    }),
  );

/**
 * A row of the caller's chat as its Compare branch copies it. The chat is theirs and shared with nobody now, but
 * others may have written in it while it was: another person's answer to a card goes as they read it, that it was
 * answered, never with what. Their question goes without what it quotes or replies to.
 */
const compareCopyOf =
  (ownerId: string | undefined, userId: string) =>
  (row: MessageRow, told: ToldAction | undefined): NewMessage => {
    const dto = row.dto as unknown as ReaderRow;
    const asker = compareAskerOf(dto, ownerId);
    const theirs = asker !== userId;
    // Their run's steps are theirs too: the branch is the caller's own, and its model reads the copy as history.
    const shown = theirs
      ? {
          ...row,
          dto: withoutOthersSteps(
            {
              ...(answersACard(dto)
                ? withheldCardAnswer(row.dto)
                : withoutExcerpts(row.dto)),
            },
            dto.messageType as string | undefined,
            dto,
          ) as unknown as typeof row.dto,
        }
      : row;
    // What stands for another person's turn or their answer to a card is nobody's words.
    const standsIn =
      (row.dto as { foreignTurn?: unknown }).foreignTurn === true ||
      (theirs && answersACard(dto));
    return copyOf(
      shown,
      theirs ? undefined : userId,
      standsIn ? undefined : saidByOf(dto, ownerId),
      told,
    );
  };

/**
 * The rows a Compare branch copies, every one before the compared question: the caller's own as stored, and other
 * people's as the page shows them to the caller (`readerView`), with the sources each was asked with. One the page does
 * not show, or shows only as failed or through a share, is a stub, as when continuing privately; so is one that could
 * not be checked. A stub stays in its row's place: the branch keeps as many rows as it was copied from.
 */
export async function compareRowsFor(
  source: ChatSessionDto,
  rows: MessageRow[],
  ownerId: string | undefined,
  caller: { userId: string; orgId: string },
  identity?: CallerIdentity,
): Promise<MessageRow[]> {
  const isTheirs = ({ dto }: MessageRow): boolean =>
    compareAskerOf(dto, ownerId) !== caller.userId;
  if (!rows.some(isTheirs)) return rows;
  const { rows: views, verdicts } = await readerView(
    { ...caller, member: true, ...(identity && { identity }) },
    source,
    rows.map(({ dto }) => dto),
    {
      member: true,
      fresh: true,
      ...(ownerId !== undefined && { ownerId }),
      perRecordFor: unlabelledAnswers,
    },
  );
  const isShown = ({ dto }: MessageRow, i: number): boolean => {
    const view = views[i] as { answerHidden?: unknown; absent?: unknown };
    return (
      dto.messageType !== 'error' &&
      view.answerHidden === undefined &&
      view.absent !== true &&
      (verdicts.get(dto._id)?.verdict ?? 'visible') === 'visible'
    );
  };
  const theirs = rows.flatMap((row, i) =>
    isTheirs(row) ? [{ row, shown: isShown(row, i) }] : [],
  );
  const taken = theirs.filter(({ shown }) => shown).map(({ row }) => row);
  const cut = await withSourcesFor(
    caller,
    taken.map(({ dto }) => dto),
  );
  const dtoOf = new Map(taken.map((row, i) => [row, cut[i]]));
  for (const { row, shown } of theirs) {
    if (shown) continue;
    const { _id, seq, messageType, authorUserId, requestedBy, senderId } =
      row.dto as MessageDto & Record<string, unknown>;
    // Whose it is stays, so that it is copied as another person's.
    dtoOf.set(row, {
      _id,
      seq,
      authorUserId,
      requestedBy,
      senderId,
      ...foreignStub(messageType),
      ...(cameWithThreadText(row.dto) && { carriedThread: true as const }),
    } as unknown as MessageDto);
  }
  return rows.map((row) => ({ ...row, dto: dtoOf.get(row) ?? row.dto }));
}

export interface CompareBranchResult {
  conversation: ChatSessionDto;
  messageCount: number;
}

/**
 * Compare models: a hidden copy of `source` holding only the messages before
 * the `user_query` `questionId`, owned by the caller and never shared. The
 * second model then answers that same question in it as an ordinary turn. The
 * question's seq is kept on the branch so a choice can cut the parent at the
 * same place even after a half-finished attempt. Artifacts are not copied: the
 * branch reads the parent's.
 */
export async function createCompareBranch(
  source: ChatSessionDto,
  question: { _id: string; seq: number },
  userId: string,
  orgId: string,
  tx?: Tx | null,
  repo: ConversationRepository = getConversationRepository(),
  /** The caller's request, which checks of what they may see (an agent behind an answer) call out as. */
  identity?: CallerIdentity,
): Promise<CompareBranchResult> {
  const unit = tx ?? undefined;
  const ownerId = idOfValue(source.initiator) ?? idOfValue(source.userId);
  // As "continue privately", which judges the whole thread at once too. Counted before anything is read or written.
  const threadLength = await repo.countMessages(source._id, orgId, {
    maxSeq: question.seq - 1,
  });
  if (threadLength > SESSION_FORK_MAX_MESSAGES)
    throw new ConflictError('This conversation is too long to copy');
  const conversation = await repo.createSession(
    {
      orgId,
      userId,
      initiator: userId,
      title: source.title,
      lastActivityAt: Date.now(),
      status: CONVERSATION_STATUS.COMPLETE,
      modelInfo: source.modelInfo,
      sessionType: 'chat',
      ...(source.projectId && {
        projectId: source.projectId,
        projectVisibility: 'private' as const,
      }),
      compareOf: source._id,
      compareFromMessageId: question._id,
      metadata: { compareFromSeq: question.seq },
      copyOf: source._id,
    },
    unit,
  );
  let messageCount = 0;
  try {
    // Together, not batch by batch: an answer is judged with its whole turn, and with the answers before it.
    const thread: MessageRow[] = [];
    for await (const batch of messagesUpTo(
      source._id,
      orgId,
      question.seq - 1,
      unit,
      repo,
    )) {
      thread.push(...batch);
    }
    const shown = await compareRowsFor(
      source,
      thread,
      ownerId,
      { userId, orgId },
      identity,
    );
    const rows = await copiesFor(
      source,
      shown.map((row, i) => withShortLabel(row, thread[i]?.dto)),
      compareCopyOf(ownerId, userId),
      thread,
    );
    const threads = new RowsLeftOut();
    threads.read(thread.map(({ dto }) => dto));
    const copied = threads.toldBy(
      rows,
      (_row, i) => thread[i]?.dto._id,
    ) as NewMessage[];
    for (let at = 0; at < copied.length; at += FORK_COPY_BATCH_SIZE) {
      const batch = copied.slice(at, at + FORK_COPY_BATCH_SIZE);
      await repo.appendMessages(conversation._id, orgId, batch, unit);
      messageCount += batch.length;
    }
  } catch (error) {
    // Without a transaction nothing rolls back: remove the half-copied branch.
    if (!sessionOf(unit)) {
      await repo.discardSession(conversation._id, orgId);
    }
    throw error;
  }
  return { conversation, messageCount };
}

/**
 * Run once a fork, a Compare branch or the turn a branch replaced is committed: rows copied from a thread may still hold
 * tool results a redaction cleared from the thread after the copy read it. Each record the session's rows name (the
 * record of a citation they link, or in `sourcesRead`) that a redaction was already requested for is redacted again,
 * which clears the copies. A redaction records its request before it reads any row, so a copy committed before that
 * request is found by its row passes, and one committed after it is found here: whichever commits last, no copy keeps
 * the text. A request the deleted-record sweep takes back meanwhile (it was for something that still exists) is not
 * made again, and its record is left alone. A failed read or redaction throws.
 */
export async function redactMarkedCitationRows(
  sessionId: string,
  orgId: string,
  repo: ConversationRepository = getConversationRepository(),
  // Every step of a record delete for a caller that has them (an admitted run's history check); else the rows'.
  redact: (
    orgId: string,
    recordIds: string[],
    request: string,
  ) => Promise<unknown> = (o, ids, request) =>
    repo.redactRecordText(o, ids, { request, stillRequested: true }),
): Promise<void> {
  const named = new Set<string>();
  for (let skip = 0; ; skip += FORK_COPY_BATCH_SIZE) {
    const rows = await repo.listMessages(sessionId, {
      orgId,
      skip,
      limit: FORK_COPY_BATCH_SIZE,
    });
    const linked = [
      ...new Set(
        rows.flatMap((r) =>
          (r.dto.citations ?? []).flatMap((link) => {
            const id = citationIdOf(link);
            return id === null ? [] : [id];
          }),
        ),
      ),
    ];
    if (linked.length > 0) {
      for (const c of await repo.getCitations(linked, orgId)) {
        const recordId = (c.metadata as { recordId?: unknown } | undefined)
          ?.recordId;
        if (typeof recordId === 'string') named.add(recordId);
      }
    }
    for (const r of rows) {
      const ids = (r.dto.sourcesRead as { recordIds?: unknown } | undefined)
        ?.recordIds;
      if (Array.isArray(ids)) {
        for (const id of ids) if (typeof id === 'string') named.add(id);
      }
    }
    if (rows.length < FORK_COPY_BATCH_SIZE) break;
  }
  if (named.size === 0) return;
  const requested = await repo.listRedactedRecordIds(orgId, [...named]);
  if (requested.length === 0) return;
  const request = randomUUID();
  const reopened = await repo.reopenRedactions(orgId, requested, request);
  if (reopened.length > 0) await redact(orgId, reopened, request);
}

/**
 * Copies the artifacts the branch's own turn (its messages from `keep` on)
 * shows into `target`, so they outlive the branch. The thread before the
 * question is the branch's copy of the parent's, whose artifacts the branch
 * only read, so it is not copied.
 */
export async function copyBranchTurnArtifacts(
  branch: ChatSessionDto,
  keep: number,
  targetId: string,
  copyArtifacts: ArtifactCopier,
  repo: ConversationRepository = getConversationRepository(),
): Promise<{ copies: ArtifactCopyMap; failed: number }> {
  const contents: string[] = [];
  for (let skip = keep; ; skip += FORK_COPY_BATCH_SIZE) {
    const rows = await repo.listMessages(branch._id, {
      orgId: branch.orgId,
      skip,
      limit: FORK_COPY_BATCH_SIZE,
    });
    for (const r of rows) {
      if (typeof r.dto.content === 'string') contents.push(r.dto.content);
    }
    if (rows.length < FORK_COPY_BATCH_SIZE) break;
  }
  const refs = collectArtifactRefs(contents);
  if (refs.length === 0) return { copies: new ArtifactCopyMap([]), failed: 0 };
  const outcome = await copyArtifacts(targetId, refs);
  if (outcome.failed.length > 0) {
    logger.warn('Could not copy some artifacts of the chosen Compare answer', {
      failed: outcome.failed.length,
    });
  }
  return {
    copies: new ArtifactCopyMap(outcome.copies),
    failed: outcome.failed.length,
  };
}

/**
 * Compare models: makes `target` end with the turn the branch answered. The
 * target keeps its first `keep` messages (the thread before the question),
 * loses every later one, and gets the branch's messages after its own copy of
 * that thread. Truncating before appending makes a repeat after a failure
 * land in the same state.
 */
/**
 * Whether a row is the chat owner's: sent, written or asked for by them, or naming nobody. The sender of a question or
 * note counts before its author: a chat's hand-over can name an earlier owner as author of what someone else sent.
 */
const isOwnersRow = (row: MessageDto, ownerId: string): boolean => {
  const sender = idOfValue((row as ReaderRow).senderId);
  const writer = WRITTEN_ROWS.has(row.messageType) ? sender : undefined;
  return (writer ?? rowAuthorOf(row, sender ?? ownerId)) === ownerId;
};

const SOMEONE_ELSES_TURN =
  'Someone else has written in this chat since the compared question, so the other answer cannot replace it';

/** Whether any row of `target` from position `keep` on is someone other than its owner's. */
export async function othersWroteFrom(
  target: ChatSessionDto,
  keep: number,
  repo: ConversationRepository = getConversationRepository(),
): Promise<boolean> {
  for (let skip = keep; ; skip += FORK_COPY_BATCH_SIZE) {
    const rows = await repo.listMessages(target._id, {
      orgId: target.orgId,
      skip,
      limit: FORK_COPY_BATCH_SIZE,
    });
    if (rows.some((r) => !isOwnersRow(r.dto, target.userId))) {
      return true;
    }
    if (rows.length < FORK_COPY_BATCH_SIZE) return false;
  }
}

/** Refuses a choice that would replace someone else's rows: a Compare branch only ever replaces its owner's. */
export async function assertOnlyOwnersRowsFrom(
  target: ChatSessionDto,
  keep: number,
  repo: ConversationRepository = getConversationRepository(),
): Promise<void> {
  if (await othersWroteFrom(target, keep, repo)) {
    throw new ConflictError(SOMEONE_ELSES_TURN);
  }
}

export async function replaceTurnWithBranch(
  target: ChatSessionDto,
  branch: ChatSessionDto,
  keep: number,
  tx?: Tx | null,
  repo: ConversationRepository = getConversationRepository(),
  copies: ArtifactCopyMap = new ArtifactCopyMap([]),
): Promise<number> {
  const unit = tx ?? undefined;
  const orgId = target.orgId;
  const stale: string[] = [];
  for (let skip = keep; ; skip += FORK_COPY_BATCH_SIZE) {
    const rows = await repo.listMessages(
      target._id,
      { orgId, skip, limit: FORK_COPY_BATCH_SIZE },
      unit,
    );
    // Read again in the transaction: a row someone wrote since the caller's check is never deleted.
    if (rows.some((r) => !isOwnersRow(r.dto, target.userId))) {
      throw new ConflictError(SOMEONE_ELSES_TURN);
    }
    stale.push(...rows.map((r) => r.dto._id));
    if (rows.length < FORK_COPY_BATCH_SIZE) break;
  }
  await repo.deleteMessages(stale, orgId, unit, target._id);

  let moved = 0;
  for (let skip = keep; ; skip += FORK_COPY_BATCH_SIZE) {
    const rows = await repo.listMessages(
      branch._id,
      { orgId, skip, limit: FORK_COPY_BATCH_SIZE, withLabels: true },
      unit,
    );
    if (rows.length > 0) {
      await repo.appendMessages(
        target._id,
        orgId,
        await copiesFor(
          branch,
          rows,
          (r, told) =>
            pointMessageAtCopies(
              copyOf(
                r,
                isOwnersRow(r.dto, branch.userId) ? branch.userId : undefined,
                saidByOf(r.dto, branch.userId),
                told,
              ) as unknown as IMessage,
              copies,
            ) as unknown as NewMessage,
        ),
        unit,
      );
      moved += rows.length;
    }
    if (rows.length < FORK_COPY_BATCH_SIZE) break;
  }
  return moved;
}
