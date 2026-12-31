/**
 * The MongoDB row writer: every write of a message row takes a change stamp from its session's `rev`, so a reader that
 * asks what changed after a `rev` never misses one. The conversation repository's message writes and the edition's
 * own row writes (`setMessageFields`) come through here.
 */
import mongoose, { ClientSession, QueryFilter, UpdateQuery } from 'mongoose';
import { PART_AUTHOR_FIELD } from '../../../../modules/agent-harness/domain/memory-parts';
import { ChatSession } from '../../../../modules/enterprise_search/schema/chat.session.schema';
import {
  ChatSessionMessage,
  NOT_REMOVED,
} from '../../../../modules/enterprise_search/schema/chat.session.message.schema';
import type {
  IChatSessionMessage,
  IChatSessionMessageDocument,
  IFeedback,
} from '../../../../modules/enterprise_search/types/conversation.interfaces';
import {
  archivedLabelHistory,
  replacedLabelHistory,
  sealAnswerForStorage,
  withoutLabelFields,
} from '../../../../modules/enterprise_search/services/conversation/privacy/label';
import { ConflictError, NotFoundError } from '../../errors';
import { newObjectId } from '../../ids';
import { toPlain } from '../../plain';
import { textAsStored } from '../../strip-nul';
import { sessionOf } from '../../mongo';
import type { Tx } from '../../uow';
import { cameWithThreadText, THREAD_OPENING } from '../../../utils/thread-text';
import { orgOfCall } from '../mongo-org';
import {
  questionAfterEdit,
  type EditedQuestion,
  type QuestionFiles,
} from '../chat-files';
import { handedOverChats } from '../hand-overs/mongo';
import type {
  MessageDto,
  NewMessage,
  QuestionCardReply,
  QuestionWriter,
} from '../types';
import { appendChanges, inChangeUnit } from '../change-rows/mongo';

type Session = ClientSession | null | undefined;

/** The Mongo session of a `Tx`, or a driver session an edition's own write already holds. */
const sessionFrom = (
  tx?: Tx | ClientSession | null,
): ClientSession | undefined =>
  tx == null ? undefined : 'store' in tx ? sessionOf(tx) : tx;

/**
 * How often an archiving write reads the row again after another write moved its version. It never writes over a version
 * it did not read (that would drop the newer version's label and shares); past this it reports a conflict.
 */
const LABEL_WRITE_ATTEMPTS = 3;

const labelConflict = (): ConflictError =>
  new ConflictError('The message changed while it was being saved. Try again.');

type StoredLabelRow = IChatSessionMessage & {
  _id: mongoose.Types.ObjectId;
  runId?: string;
  contentRev?: number;
};

/** The fields that hold a row's text: a write of any of them, or of a path inside one, moves its `contentRev`. */
const TEXT_FIELDS = ['content', 'parts'] as const;

const isTextPath = (path: string): boolean =>
  TEXT_FIELDS.some((field) => path === field || path.startsWith(`${field}.`));

const writesText = (
  fields: Record<string, unknown>,
  unset: readonly string[] = [],
): boolean => [...Object.keys(fields), ...unset].some(isTextPath);

/**
 * A row's text as one comparable value, as the answer label's content hash reads it (keys in one order, U+0000 removed,
 * an id as its hex, so PostgreSQL's equality agrees). `parts` is a Mixed array, so every key in it, `_id` included, is
 * the part's own data.
 */
const canonical = (value: unknown): unknown => {
  if (typeof value === 'string') return textAsStored(value);
  if (value === null || typeof value !== 'object') return value;
  const toJSON = (value as { toJSON?: unknown }).toJSON;
  if (typeof toJSON === 'function')
    return canonical((toJSON as () => unknown).call(value));
  if (Array.isArray(value)) return value.map(canonical);
  return Object.fromEntries(
    Object.keys(value)
      .sort()
      .map((key) => [key, canonical((value as Record<string, unknown>)[key])]),
  );
};

const textOf = (row: { content?: unknown; parts?: unknown }): string =>
  JSON.stringify(
    canonical({ content: row.content ?? '', parts: row.parts ?? [] }),
  );

/** A message row as it leaves the store: never with its label, which no caller returns to a client. */
export const messageOf = (doc: unknown): MessageDto => {
  // The content revision and who put the files there stay in the store; a write that hands the row back may carry them.
  const {
    contentRev: _contentRev,
    filesPutBy: _filesPutBy,
    ...row
  } = toPlain<MessageDto & { contentRev?: number; filesPutBy?: unknown }>(doc);
  return withoutLabelFields(row);
};

/**
 * A write that archives a label is made only while the row is still as it was read: at the version read, and with no
 * stamped change since (a share added at the same version, or a consent changed in its history, takes a stamp).
 */
const sameLabelVersion = (row: {
  labelVer?: unknown;
  changeRev?: unknown;
}): QueryFilter<IChatSessionMessageDocument> => ({
  ...(typeof row.labelVer === 'string'
    ? { labelVer: row.labelVer }
    : { labelVer: { $exists: false } }),
  ...(typeof row.changeRev === 'number'
    ? { changeRev: row.changeRev }
    : // matches a row stored with no stamp, or a null one
      { changeRev: null }),
});

/** The row with its label fields, which no ordinary read selects. */
const readWithLabel = async (
  filter: QueryFilter<IChatSessionMessageDocument>,
  session: Session,
): Promise<StoredLabelRow | null> =>
  await ChatSessionMessage.findOne(
    filter,
    '+provenance +labelHistory +consentTo +contentRev',
    { session: session ?? undefined, lean: true },
  );

/**
 * Takes a block of `n` sequence numbers and `n` change stamps from the session's counters in one atomic `$inc` (the
 * unique `{sessionId, seq}` index is the backstop) and moves `lastActivityAt` forward, so an append writes the session
 * once. The block ends at the returned values. `seq` is a sort key only: gaps are legal.
 */
const allocateRows = async (
  sessionId: string,
  orgId: string,
  n: number,
  session: Session,
  touch: boolean,
): Promise<{ endSeq: number; endRev: number }> => {
  // A deleted session takes no new rows: one landing during its purge would be left for no purge to find.
  const updated = await ChatSession.findOneAndUpdate(
    { _id: sessionId, orgId, isDeleted: { $ne: true } },
    {
      $inc: { nextSeq: n, rev: n },
      ...(touch && { $max: { lastActivityAt: Date.now() } }),
    },
    {
      returnDocument: 'after',
      projection: { nextSeq: 1, rev: 1 }, // overrides the schema's `select: false` for this one read
      session: session ?? undefined,
    },
  );
  if (!updated) {
    throw new NotFoundError(
      'Chat session not found while allocating message sequence',
    );
  }
  return { endSeq: updated.nextSeq as number, endRev: updated.rev as number };
};

/**
 * Takes `k` change stamps from the session's `rev` for rows changed in place and returns the first; the block is
 * `[first .. first + k - 1]`. Taken in the same transaction as the row write, before it: then no reader can see the
 * new `rev` without the row.
 */
export const reserveChangeRevs = async (
  sessionId: { toString(): string } | string,
  k: number,
  tx?: Tx | ClientSession | null,
  orgId?: string,
): Promise<number> => {
  const updated = await ChatSession.findOneAndUpdate(
    { _id: String(sessionId), orgId: orgOfCall(orgId) },
    { $inc: { rev: k } },
    {
      returnDocument: 'after',
      projection: { rev: 1 },
      session: sessionFrom(tx),
    },
  );
  if (!updated) {
    throw new NotFoundError('Chat session not found');
  }
  return (updated.rev as number) - k + 1;
};

/**
 * Appends rows after the session's last, each stamped; `sealed` rows already carry their version and label. Without
 * `touch` the session's activity stays as it is (a session created with its first message).
 */
export async function appendRows(
  sessionId: string,
  orgId: string,
  messages: NewMessage[],
  tx?: Tx,
  sealed = false,
  touch = true,
): Promise<MessageDto[]> {
  if (messages.length === 0) return [];
  const session = sessionOf(tx);
  const { endSeq, endRev } = await allocateRows(
    sessionId,
    orgId,
    messages.length,
    session,
    touch,
  );
  const startSeq = endSeq - messages.length + 1;
  const startRev = endRev - messages.length + 1;
  const toInsert = messages.map((message, i) => ({
    ...(sealed ? message : sealAnswerForStorage(message)),
    sessionId,
    orgId,
    seq: startSeq + i,
    changeRev: startRev + i,
  }));
  const inserted = await ChatSessionMessage.insertMany(toInsert, {
    ordered: true,
    session,
  });
  // An insert hands back the documents it built, label included: every caller gets them without it.
  return inserted.map(messageOf);
}

/**
 * Replaces one row's content wholesale, keeping its `_id`/`sessionId`/`orgId`/`seq` (a regeneration discards the old
 * citations and feedback). The row gets a fresh change stamp, taken before it is written, and the label of the version
 * it replaces is archived whole into `labelHistory` in the same write.
 */
const timeOf = (at: unknown): number | null =>
  at instanceof Date
    ? at.getTime()
    : at == null
      ? null
      : new Date(at as string).getTime();

export async function replaceRow(
  messageId: string,
  orgId: string,
  newContent: NewMessage,
  tx?: Tx,
  sealed = false,
  onReplaced?: (
    previousCitationIds: string[],
    textChanged: boolean,
    /** When it was said moved (a regenerated answer): readers keyed by that time are told, the revision is not. */
    saidChanged: boolean,
  ) => void,
): Promise<MessageDto | null> {
  const session = sessionOf(tx);
  // The history comes from the stored row, never from the new content.
  const { labelHistory: _carried, ...next } = sealed
    ? newContent
    : sealAnswerForStorage(newContent);
  for (let attempt = 1; ; attempt += 1) {
    // A retired row is never written over: the replacement would drop its `removedAt` and show it again.
    const existing = await readWithLabel(
      { _id: messageId, orgId, ...NOT_REMOVED },
      session,
    );
    if (!existing) return null;
    const changeRev = await reserveChangeRevs(
      existing.sessionId,
      1,
      session,
      orgId,
    );
    const labelHistory = replacedLabelHistory(existing);
    // The same text written again is the same version.
    const textChanged = textOf(existing) !== textOf(next);
    const replaced = await ChatSessionMessage.findOneAndReplace(
      {
        _id: messageId,
        orgId,
        ...NOT_REMOVED,
        ...sameLabelVersion(existing),
        // Still at the version read: a text write in between (a redaction) is not overwritten under its revision.
        contentRev: existing.contentRev
          ? existing.contentRev
          : { $in: [null, 0] },
      },
      {
        ...next,
        ...(labelHistory && { labelHistory }),
        sessionId: existing.sessionId,
        orgId: existing.orgId,
        seq: existing.seq,
        changeRev,
        contentRev: (existing.contentRev ?? 0) + (textChanged ? 1 : 0),
      },
      { returnDocument: 'after', session, runValidators: true },
    );
    if (replaced) {
      // the citations the replaced version named, read with it
      onReplaced?.(
        (existing.citations ?? []).flatMap((c) =>
          c.citationId ? [String(c.citationId)] : [],
        ),
        textChanged,
        timeOf(existing.createdAt) !== timeOf(replaced.createdAt),
      );
      return messageOf(replaced);
    }
    if (attempt >= LABEL_WRITE_ATTEMPTS) throw labelConflict();
  }
}

/**
 * Changes some fields of one row of `sessionId` of `orgId` in place and gives it a fresh change stamp. `filter` names
 * the row; any other condition in it must still hold. False when no row matched; a removed row never does. `unset`
 * names fields the same write removes. The edition's own row writes use it with their own conditions; a write of the
 * row's text also writes its change row, in the same transaction (on a standalone server, after it: see `appendChanges`).
 */
export const setMessageFields = async (
  sessionId: { toString(): string } | string,
  orgId: string,
  filter: QueryFilter<IChatSessionMessageDocument>,
  fields: Record<string, unknown>,
  tx?: Tx | ClientSession | null,
  unset: readonly string[] = [],
): Promise<boolean> => {
  if (!writesText(fields, unset))
    return (
      await writeMessageFields(sessionId, orgId, filter, fields, tx, unset)
    ).matched;
  const write = async (
    session: ClientSession | undefined,
  ): Promise<boolean> => {
    const row = await ChatSessionMessage.findOne(
      { ...filter, sessionId: String(sessionId), orgId, ...NOT_REMOVED },
      { _id: 1 },
      { session },
    ).lean();
    if (!row) return false;
    const written = await writeMessageFields(
      sessionId,
      orgId,
      { ...filter, _id: row._id },
      fields,
      session,
      unset,
    );
    if (written.textChanged)
      await appendChanges(
        [
          {
            orgId,
            sessionId: String(sessionId),
            kind: 'messages.rewritten',
            messageIds: [String(row._id)],
          },
        ],
        session,
      );
    return written.matched;
  };
  const session = sessionFrom(tx);
  return session
    ? write(session)
    : inChangeUnit(undefined, (unit) => write(sessionOf(unit)));
};

/**
 * `setMessageFields` without its change row: for a caller that writes the row's change itself (a retirement). Says
 * whether a row matched and whether its text changed (only then does its `contentRev` move).
 */
const writeMessageFields = async (
  sessionId: { toString(): string } | string,
  orgId: string,
  filter: QueryFilter<IChatSessionMessageDocument>,
  fields: Record<string, unknown>,
  tx?: Tx | ClientSession | null,
  unset: readonly string[] = [],
  /** The row as the caller already read it, when it did: its text is not read again. */
  known?: {
    _id?: unknown;
    content?: unknown;
    parts?: unknown;
    contentRev?: number;
  },
): Promise<{ matched: boolean; textChanged: boolean }> => {
  const session = sessionFrom(tx);
  const changeRev = await reserveChangeRevs(sessionId, 1, session, orgId);
  const where = {
    ...filter,
    sessionId: String(sessionId),
    orgId,
    ...NOT_REMOVED,
  };
  const text = writesText(fields, unset);
  const update = (bump: boolean): UpdateQuery<IChatSessionMessageDocument> => ({
    $set: { ...fields, changeRev },
    ...(unset.length > 0 && {
      $unset: Object.fromEntries(unset.map((field) => [field, 1])),
    }),
    ...(bump && { $inc: { contentRev: 1 } }),
  });
  if (!text) {
    const result = await ChatSessionMessage.updateOne(where, update(false), {
      session,
      runValidators: true,
    });
    return { matched: result.matchedCount > 0, textChanged: false };
  }
  // A text write compares the text it leaves with the text it read: the same text is the same version, and moves no
  // revision. The text it leaves is worked out from the row as read (a path inside a field included), so the write and
  // its revision go in one command, made only at the revision read: a text write that lands in between (on a
  // standalone server, where nothing else orders them) is compared with, never written over unseen.
  type Text = {
    _id?: unknown;
    content?: unknown;
    parts?: unknown;
    contentRev?: number;
  };
  let seen: Text | undefined = known;
  for (let attempt = 1; ; attempt += 1) {
    const before: Text | null =
      seen ??
      (await ChatSessionMessage.findOne(
        where,
        { content: 1, parts: 1, contentRev: 1 },
        { session, lean: true },
      ));
    seen = undefined;
    if (!before) return { matched: false, textChanged: false };
    // A positional path (`parts.$.content`) names an element only the server resolves: taken as new text, so the
    // revision moves and readers re-read (a notice too many, never one too few).
    const positional = [...Object.keys(fields), ...unset].some(
      (path) =>
        isTextPath(path) && path.split('.').some((key) => key.startsWith('$')),
    );
    const changed =
      positional || textOf(textAfter(before, fields, unset)) !== textOf(before);
    const result = await ChatSessionMessage.updateOne(
      {
        ...where,
        contentRev: before.contentRev ? before.contentRev : { $in: [null, 0] },
      },
      update(changed),
      { session, runValidators: true },
    );
    if (result.matchedCount > 0) return { matched: true, textChanged: changed };
    // Not the revision read any more, or not a row the filter names at all.
    const still = await ChatSessionMessage.findOne(
      where,
      { _id: 1 },
      { session, lean: true },
    );
    if (!still) return { matched: false, textChanged: false };
    if (attempt >= LABEL_WRITE_ATTEMPTS) throw labelConflict();
  }
};

/**
 * The text a write leaves, worked out from the row as read: each text path set or removed as MongoDB does it (a path
 * through an array takes its index; a removed array element reads as null).
 */
const textAfter = (
  before: { content?: unknown; parts?: unknown },
  fields: Record<string, unknown>,
  unset: readonly string[],
): { content?: unknown; parts?: unknown } => {
  const plain = (value: unknown): unknown =>
    value === undefined
      ? undefined
      : (JSON.parse(JSON.stringify(value)) as unknown);
  const draft = plain({
    content: before.content,
    parts: before.parts,
  }) as Record<string, unknown>;
  const at = (path: string, value: unknown, remove: boolean): void => {
    const keys = path.split('.');
    const last = keys.pop() ?? '';
    let node: Record<string, unknown> = draft;
    for (const key of keys) {
      const next = node[key];
      if (next === null || typeof next !== 'object') {
        if (remove) return;
        node[key] = {};
      }
      node = node[key] as Record<string, unknown>;
    }
    if (!remove) node[last] = plain(value);
    // MongoDB leaves an array alone when the unset index is past its end.
    else if (Array.isArray(node)) {
      if (Number(last) < node.length) node[Number(last)] = null;
    } else Reflect.deleteProperty(node, last);
  };
  for (const [path, value] of Object.entries(fields))
    if (isTextPath(path)) at(path, value, false);
  for (const path of unset) if (isTextPath(path)) at(path, undefined, true);
  return draft;
};

/**
 * Rewrites a question's text (and its files, when given), stamped; a removed row is never matched. New text is
 * `writer.saidBy`'s words for the memory parts registry. Null text leaves it as it is stored.
 */
export async function rewriteQuestion(
  messageId: string,
  orgId: string,
  sessionId: string,
  content: string | null,
  files: QuestionFiles | undefined,
  tx?: Tx,
  /** Told whether its words, or whose question it is, changed. */
  onRewritten?: (changed: boolean) => void,
  writer?: QuestionWriter,
  cardReply?: QuestionCardReply,
): Promise<MessageDto | null> {
  const session = sessionOf(tx);
  // Only a session of the org takes the stamp: an id from elsewhere changes nothing.
  const changeRev = await reserveChangeRevs(sessionId, 1, session, orgId).catch(
    (e: unknown) => {
      if (e instanceof NotFoundError) return null;
      throw e;
    },
  );
  if (changeRev === null) return null;
  const question: QueryFilter<IChatSessionMessageDocument> = {
    _id: messageId,
    orgId,
    sessionId,
    messageType: 'user_query',
    ...NOT_REMOVED,
  };
  const before =
    typeof files?.putBy === 'string' || writer !== undefined
      ? await ChatSessionMessage.findOne(question, {
          'attachments.recordId': 1,
          filesPutBy: 1,
          seq: 1,
          senderId: 1,
          authorUserId: 1,
          requestedBy: 1,
          copied: 1,
        })
          .session(session ?? null)
          .lean<EditedQuestion>()
      : null;
  const chat =
    writer &&
    (await handedOverChats([sessionId], orgId, session)).get(sessionId);
  const { becomes, filesPutBy } = questionAfterEdit(
    before ?? { seq: 0 },
    before ? chat : undefined,
    files,
    writer?.userId,
  );
  const $set: Record<string, unknown> = {
    ...(content !== null && { content }),
    changeRev,
    ...(files && { attachments: files.attachments }),
    ...(filesPutBy && { filesPutBy }),
    ...(becomes && {
      authorUserId: writer?.userId,
      referenceData: writer?.referenceData ?? [],
      ...(writer?.appliedFilters && { appliedFilters: writer.appliedFilters }),
    }),
  };
  const note = `metadata.${PART_AUTHOR_FIELD}`;
  const saidBy = writer?.saidBy;
  // A field cannot be set inside a stored null.
  if (saidBy)
    await ChatSessionMessage.updateOne(
      { ...question, metadata: { $type: 'null' } },
      { $set: { metadata: {} } },
      { session },
    );
  // As at a retirement: a question from before the mark tells what it came with by its text alone, and the text goes.
  if (content !== null)
    await ChatSessionMessage.updateOne(
      { ...question, content: { $regex: `^${THREAD_OPENING}` } },
      { $set: { carriedThread: true } },
      { session },
    );
  /** The write, with whose words they are when they are new or the question is somebody else's now. */
  const writeOf = (newText: boolean): Record<string, unknown> => {
    const noted = becomes || (newText && saidBy !== undefined);
    const open = newText ? cardReply?.openCardReply : undefined;
    const $unset = {
      // New words are a new message: the ids and the decision stored with the old words say nothing of them.
      ...(newText && { answers: 1 }),
      ...(newText && open === undefined && { openCardReply: 1 }),
      ...(noted && !saidBy && { [note]: 1 }),
      ...(becomes && {
        senderId: 1,
        requestedBy: 1,
        ...(!writer?.appliedFilters && { appliedFilters: 1 }),
      }),
    };
    return {
      $set: {
        ...$set,
        ...(noted && saidBy ? { [note]: saidBy } : {}),
        ...(open !== undefined && { openCardReply: open }),
      },
      ...(Object.keys($unset).length > 0 && { $unset }),
      ...(newText && { $inc: { contentRev: 1 } }),
    };
  };
  // New text is a new version; the same text written again (with new files, say) keeps the one it has. Without a
  // transaction the text can change between the two tries, so they are tried again.
  for (let attempt = 1; ; attempt += 1) {
    // Compared as the text reads (U+0000 removed, as PostgreSQL stores it); stored as written.
    const same = {
      $eq: [
        {
          $replaceAll: {
            input: { $ifNull: ['$content', ''] },
            find: '\u0000',
            replacement: '',
          },
        },
        // A literal: text that reads like `$content` is text, not a field path.
        { $literal: textAsStored(content ?? '') },
      ],
    };
    const rewritten: unknown =
      content === null
        ? null
        : await ChatSessionMessage.findOneAndUpdate(
            { ...question, $expr: { $not: [same] } },
            writeOf(true),
            { returnDocument: 'after', session },
          );
    const updated: unknown =
      rewritten ??
      (await ChatSessionMessage.findOneAndUpdate(
        content === null ? question : { ...question, $expr: same },
        writeOf(false),
        { returnDocument: 'after', session },
      ));
    // In a transaction both tries read one snapshot: a miss there is a question that is not there.
    if (updated) {
      onRewritten?.(rewritten !== null || becomes);
      return messageOf(updated);
    }
    if (session) return null;
    if (attempt >= LABEL_WRITE_ATTEMPTS) {
      // Still there, but changed under every try: a conflict the caller can retry, never a missing question.
      const live = await ChatSessionMessage.findOne(
        question,
        { _id: 1 },
        { lean: true },
      );
      if (live) throw labelConflict();
      return null;
    }
  }
}

/**
 * Removes one row: it stays as an emptied, stamped marker. An answer's label is archived with the time it was retired,
 * and the row gets a new version with no label.
 */
const retireRow = async (
  _id: string,
  scope: { sessionId: string; orgId: string },
  emptied: Record<string, unknown>,
  removedAt: Date,
  session: Session,
): Promise<string[] | null> => {
  const target = { _id, orgId: scope.orgId };
  for (let attempt = 1; ; attempt += 1) {
    const stored = await readWithLabel(
      { ...target, sessionId: scope.sessionId, ...NOT_REMOVED },
      session,
    );
    if (!stored) return null;
    // the citations the row named, which its retirement empties
    const cited = (stored.citations ?? []).flatMap((c) =>
      c.citationId ? [String(c.citationId)] : [],
    );
    const labelHistory = archivedLabelHistory(stored, removedAt);
    // What it came with is told by its text alone in a row from before the mark, and the text goes.
    const left = {
      ...emptied,
      ...(cameWithThreadText(stored) && { carriedThread: true }),
    };
    if (!labelHistory) {
      return (
        await writeMessageFields(
          scope.sessionId,
          scope.orgId,
          target,
          left,
          session,
          [],
          stored,
        )
      ).matched
        ? cited
        : null;
    }
    const retired = await writeMessageFields(
      scope.sessionId,
      scope.orgId,
      { ...target, ...sameLabelVersion(stored) },
      { ...left, labelVer: newObjectId(), labelHistory },
      session,
      ['provenance'],
      stored,
    );
    if (retired.matched) return cited;
    if (attempt >= LABEL_WRITE_ATTEMPTS) throw labelConflict();
  }
};

/** Removes rows of one session, each kept as an emptied, stamped marker; which it removed, and the citations they named. */
export async function retireRows(
  sessionId: string,
  orgId: string,
  messageIds: readonly string[],
  removedBy: string | undefined,
  tx?: Tx,
): Promise<{ retired: number; citationIds: string[]; ids: string[] }> {
  const session = sessionOf(tx);
  const removedAt = new Date();
  const emptied = {
    removedAt,
    ...(removedBy && { removedBy }),
    content: '',
    tools: [],
    parts: [],
    citations: [],
  };
  const ids: string[] = [];
  const citationIds: string[] = [];
  // A malformed id names no row.
  for (const id of messageIds.filter((m) => mongoose.isValidObjectId(m))) {
    const cited = await retireRow(
      id,
      { sessionId, orgId },
      emptied,
      removedAt,
      session,
    );
    if (cited) {
      ids.push(id);
      citationIds.push(...cited);
    }
  }
  return { retired: ids.length, citationIds, ids };
}

/** Records on an answer that a failed try to generate it again acted (`markAnswerActed`). Not stamped. */
export async function putActed(
  messageId: string,
  orgId: string,
  tx?: Tx,
): Promise<void> {
  await ChatSessionMessage.findOneAndUpdate(
    { _id: messageId, orgId, ...NOT_REMOVED },
    { $set: { 'metadata.ranAction': 'yes' } },
    { session: sessionOf(tx) },
  );
}

/**
 * Records one user's feedback on a message, replacing any entry they gave before, in one atomic update. Not stamped: a
 * reader only ever sees their own vote.
 */
export async function putFeedback(
  messageId: string,
  orgId: string,
  feedbackEntry: unknown,
  tx?: Tx,
): Promise<MessageDto | null> {
  // An update pipeline skips schema casting and validation, so the entry gets them here.
  const row = new ChatSessionMessage({ feedback: [feedbackEntry] });
  await row.validate(['feedback']);
  const entry = (
    row.feedback?.[0] as unknown as mongoose.Document
  ).toObject() as IFeedback;
  const updated = await ChatSessionMessage.findOneAndUpdate(
    // a retired row takes no feedback: it is the missing message a normal read reports
    { _id: messageId, orgId, ...NOT_REMOVED },
    [
      {
        $set: {
          feedback: {
            $concatArrays: [
              {
                $filter: {
                  input: { $ifNull: ['$feedback', []] },
                  cond: {
                    $ne: ['$$this.feedbackProvider', entry.feedbackProvider],
                  },
                },
              },
              // Literal, so text that looks like `$field` is stored, never evaluated.
              { $literal: [entry] },
            ],
          },
        },
      },
    ],
    { returnDocument: 'after', updatePipeline: true, session: sessionOf(tx) },
  );
  return updated ? messageOf(updated) : null;
}
