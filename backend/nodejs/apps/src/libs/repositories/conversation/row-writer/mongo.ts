/**
 * The MongoDB row writer: every write of a message row takes a change stamp from its session's `rev`, so a reader that
 * asks what changed after a `rev` never misses one. The conversation repository's message writes and the edition's
 * own row writes (`setMessageFields`) come through here.
 */
import mongoose, { ClientSession, QueryFilter } from 'mongoose';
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
import { sessionOf } from '../../mongo';
import type { Tx } from '../../uow';
import { orgOfCall } from '../mongo-org';
import type { MessageDto, NewMessage } from '../types';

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
};

/** A message row as it leaves the store: never with its label, which no caller returns to a client. */
export const messageOf = (doc: unknown): MessageDto =>
  withoutLabelFields(toPlain<MessageDto>(doc));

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
    '+provenance +labelHistory +consentTo',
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
export async function replaceRow(
  messageId: string,
  orgId: string,
  newContent: NewMessage,
  tx?: Tx,
  sealed = false,
  onReplaced?: (previousCitationIds: string[]) => void,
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
    const replaced = await ChatSessionMessage.findOneAndReplace(
      {
        _id: messageId,
        orgId,
        ...NOT_REMOVED,
        ...sameLabelVersion(existing),
      },
      {
        ...next,
        ...(labelHistory && { labelHistory }),
        sessionId: existing.sessionId,
        orgId: existing.orgId,
        seq: existing.seq,
        changeRev,
      },
      { returnDocument: 'after', session, runValidators: true },
    );
    if (replaced) {
      // the citations the replaced version named, read with it
      onReplaced?.(
        (existing.citations ?? []).flatMap((c) =>
          c.citationId ? [String(c.citationId)] : [],
        ),
      );
      return messageOf(replaced);
    }
    if (attempt >= LABEL_WRITE_ATTEMPTS) throw labelConflict();
  }
}

/**
 * Changes some fields of one row of `sessionId` of `orgId` in place and gives it a fresh change stamp. `filter` names
 * the row; any other condition in it must still hold. False when no row matched; a removed row never does. `unset`
 * names fields the same write removes. The edition's own row writes use it with their own conditions.
 */
export const setMessageFields = async (
  sessionId: { toString(): string } | string,
  orgId: string,
  filter: QueryFilter<IChatSessionMessageDocument>,
  fields: Record<string, unknown>,
  tx?: Tx | ClientSession | null,
  unset: readonly string[] = [],
): Promise<boolean> => {
  const session = sessionFrom(tx);
  const changeRev = await reserveChangeRevs(sessionId, 1, session, orgId);
  const result = await ChatSessionMessage.updateOne(
    { ...filter, sessionId: String(sessionId), orgId, ...NOT_REMOVED },
    {
      $set: { ...fields, changeRev },
      ...(unset.length > 0 && {
        $unset: Object.fromEntries(unset.map((field) => [field, 1])),
      }),
    },
    { session, runValidators: true },
  );
  return result.matchedCount > 0;
};

/** Rewrites a question's text (and its files, when given), stamped; a removed row is never matched. */
export async function rewriteQuestion(
  messageId: string,
  orgId: string,
  sessionId: string,
  content: string,
  attachments: unknown,
  tx?: Tx,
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
  const updated = await ChatSessionMessage.findOneAndUpdate(
    {
      _id: messageId,
      orgId,
      sessionId,
      messageType: 'user_query',
      ...NOT_REMOVED,
    },
    { $set: { content, changeRev, ...(attachments ? { attachments } : {}) } },
    { returnDocument: 'after', session },
  );
  return updated ? messageOf(updated) : null;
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
    if (!labelHistory) {
      return (await setMessageFields(
        scope.sessionId,
        scope.orgId,
        target,
        emptied,
        session,
      ))
        ? cited
        : null;
    }
    const retired = await setMessageFields(
      scope.sessionId,
      scope.orgId,
      { ...target, ...sameLabelVersion(stored) },
      { ...emptied, labelVer: newObjectId(), labelHistory },
      session,
      ['provenance'],
    );
    if (retired) return cited;
    if (attempt >= LABEL_WRITE_ATTEMPTS) throw labelConflict();
  }
};

/** Removes rows of one session, each kept as an emptied, stamped marker; how many it removed, and the citations they named. */
export async function retireRows(
  sessionId: string,
  orgId: string,
  messageIds: readonly string[],
  removedBy: string | undefined,
  tx?: Tx,
): Promise<{ retired: number; citationIds: string[] }> {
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
  let retired = 0;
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
      retired += 1;
      citationIds.push(...cited);
    }
  }
  return { retired, citationIds };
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
  // eslint-disable-next-line @typescript-eslint/no-deprecated -- a synchronous schema check, without middleware
  const invalid = row.validateSync(['feedback']);
  if (invalid) {
    throw invalid;
  }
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
