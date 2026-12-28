import { createHash } from 'node:crypto';
import type { AppConfig } from '../../tokens_manager/config/config';
import { getConversationRepository } from '../../../libs/repositories/conversation';
import { NO_RECORD_OPTIONS } from '../../../libs/utils/card-options-access';
import type { OwnAnswerCheck } from '../../agent-harness/application/own-answers';
import {
  LiveSources,
  type OwnBroughtCheck,
  type OwnSourceCheck,
} from '../../agent-harness/projection/live-sources';
import type { SenderHistoryCheck } from '../../agent-harness/application/sender-history';
import { historySender } from '../../agent-harness/domain/session-audience';
import {
  withSourcesLeft,
  withUnnamedWords,
  type SourcesGiven,
} from '../../agent-harness/domain/sources-given';
import {
  ON_BEHALF_OF_READER,
  rowAuthorOf,
} from '../services/conversation/privacy/visibility';
import type { IMessage } from '../types/conversation.interfaces';
import { answersOnlyTurns } from './earlier-turns';
import { carriesThreadText } from '../../../libs/utils/thread-text';
import { searchedScopeOf } from './ai-chat-payload';
import { storedScopeOf } from './stored-scope';
import { formatPreviousConversations, getMessages } from './utils';
import {
  ANSWER_LOST,
  askerOf,
  broughtBy,
  givenWithPicks,
  leftOutOfHistory,
  messageActor,
  newReadable,
  readableRecordIds,
  redactConversationFor,
  redactMessagesFor,
  redactWithTurns,
  sourcesGivenBy,
  viewerOf,
  type Viewer,
  type ViewerMessage,
} from './viewer-redaction';

/**
 * Two checks the agent harness asks of the conversation module about a person's own answers, both by the verdict their
 * chat shows them: which earlier answers a new turn's model may be given, and whether a finished run's answer still
 * shows, which its run views then follow.
 */

type Row = IMessage & {
  _id?: unknown;
  seq: number;
  answerHidden?: unknown;
  /** Another person's failed answer, as the chat's page gives it: that it failed, not why. */
  reasonWithheld?: unknown;
};

/** A turn waits this long for the check of its history; what it could not check by then is left out. */
const HISTORY_CHECK_MS = 5000;

const isAnswer = (row: Row): boolean =>
  row.messageType === 'bot_response' || row.messageType === 'error';

const isHidden = (row: Row): boolean =>
  row.answerHidden !== undefined && row.answerHidden !== null;

/** An answer left out: that it was given, and when, never what it said, cited or returned. */
const leftOut = (row: Row): Row => ({
  _id: row._id,
  seq: row.seq,
  messageType: row.messageType,
  createdAt: row.createdAt,
  content: '',
  answerHidden: ANSWER_LOST,
});

/**
 * What a new turn's model is given of the chat's earlier turns (`SenderHistoryCheck`). While its sender can open every
 * source of their earlier answers it gets them all, and the turn is an ordinary one.
 *
 * Once they can't, an answer the chat hides from them is left out, and so is one whose run read a lost one, whether it
 * cites it or not. An answer that stays goes as its text only, since what its tools returned may hold a source that is
 * left out. The turn a regeneration leaves counts too: an engine's state would still hold it. An answer that can't say
 * all it read is no loss: its own results stay out of the history (`asHistory`), and the turn is an ordinary one.
 * What a service agent read is the agent's, not the sender's to have lost: it is lost once the agent can't open it. Another participant's turns go as stubs; an
 * answer of theirs that a chat of the sender's own holds as part of it, as a copy does, counts like the sender's. A
 * record that was deleted and removed everywhere leaves nothing out.
 */
export const senderHistoryCheck =
  (appConfig: () => AppConfig): SenderHistoryCheck =>
  async ({ orgId, actorId, sessionId, agentKey, leaving, picks }) => {
    const viewer = viewerOf(actorId, orgId);
    const agentChat = agentKey !== undefined;
    const picksGiven = (
      filters: object | undefined,
      given: SourcesGiven | Promise<SourcesGiven>,
    ): Promise<SourcesGiven> =>
      givenWithPicks(appConfig(), viewer, filters, given, {
        agentChat,
        // What the turn searches counts, whatever its question shows as picked.
        sent: searchedScopeOf(picks),
        timeoutMs: HISTORY_CHECK_MS,
      });
    const asked = storedScopeOf(picks ?? {});
    if (sessionId === undefined)
      return {
        given: await picksGiven(asked, { recordIds: [], complete: true }),
      };
    const repo = getConversationRepository();
    const [session, stored] = await Promise.all([
      repo.findHarnessSession(sessionId, orgId),
      getMessages(sessionId, {
        orgId,
        populateCitations: true,
        withLabels: true,
        // An earlier owner's rows name them, so they are no turn of the owner's now.
        withSenders: true,
      }) as Promise<Row[]>,
    ]);
    // Not a chat of this org: the store refuses the turn.
    if (session === null) return null;
    const ownerId = session.session.userId;
    const authorOf = (row: Row): string =>
      row.senderId != null
        ? String(row.senderId)
        : (rowAuthorOf(row, ownerId) ?? ownerId);
    const isOwn = (row: Row): boolean => authorOf(row) === actorId;
    const isBranch = session.session.compareOf != null;
    // Whose answers leave the history to this check once their sender can't open a source: their own, and in a chat of
    // theirs those of another person that no `senderId` names.
    const isCounted = (row: Row): boolean =>
      isOwn(row) || (actorId === ownerId && (row.senderId == null || isBranch));
    // Whose rows this check then gives as they are: the sender's own, and in a chat of theirs the rows it was copied
    // with. A Compare branch is a copy as a whole. Every other row is another participant's, whichever field names them.
    const isGiven = (row: Row): boolean =>
      isOwn(row) ||
      (actorId === ownerId &&
        (isBranch || (row.senderId == null && row.copied === true)));
    const through = Math.max(0, ...stored.map((row) => row.seq));
    const rows = beforeTurnOf(stored, leaving);
    // The question asked again can repeat what a thread said, whose sources nobody names.
    const named = (given: SourcesGiven): SourcesGiven =>
      rows.length < stored.length &&
      carriesThreadText(stored[rows.length]?.content)
        ? withUnnamedWords(given)
        : given;
    // A turn asked again keeps the sources its stored question picked.
    const filters =
      rows.length < stored.length ? stored[rows.length]?.appliedFilters : asked;
    if (!stored.some(isAnswer))
      return {
        given: named(
          await picksGiven(filters, { recordIds: [], complete: true }),
        ),
        shownRuns: [],
        through,
      };

    const known = newReadable();
    known.deadline = Date.now() + HISTORY_CHECK_MS;
    // A copied row can be nobody's, or noted as another's: judged as with the harness off (`historyForModel`).
    const askedBy = (message: ViewerMessage): string =>
      askerOf(message, actorId, ownerId);
    const judged = (await redactMessagesFor(
      appConfig(),
      viewer,
      stored as unknown as ViewerMessage[],
      (message) => authorOf(message as unknown as Row),
      {
        known,
        timeoutMs: HISTORY_CHECK_MS,
        whole: true,
        askedBy,
        ...(agentChat && { agentChat, agentKey }),
      },
    )) as unknown as Row[];

    const cut = await leftOutOfHistory(
      appConfig(),
      viewer,
      stored as unknown as ViewerMessage[],
      {
        isOwn: (_message, i) => isCounted(stored[i] as Row),
        isHidden: (_message, i) => {
          const seen = judged[i];
          return seen === undefined || isHidden(seen);
        },
        askedBy,
        known,
        timeoutMs: HISTORY_CHECK_MS,
        ...(agentChat && { agentKey }),
      },
    );

    const isOpen = (i: number): boolean => {
      const seen = judged[i];
      return seen !== undefined && !isHidden(seen) && !cut.answers.has(i);
    };
    // The answers of each run of the others. A model is given a run whole, so all of them have to be shown.
    const othersRuns = new Map<string, number[]>();
    stored.forEach((row, i) => {
      if (isAnswer(row) && !isOwn(row) && row.runId != null)
        othersRuns.set(row.runId, [...(othersRuns.get(row.runId) ?? []), i]);
    });
    const openRuns = [...othersRuns].filter(([, answers]) =>
      answers.every(isOpen),
    );
    // The chat's page holds back more than a row's own sources tell: what came after an answer hidden from its reader.
    const page =
      openRuns.length === 0
        ? []
        : (
            await redactConversationFor(
              appConfig(),
              viewer,
              { ...session.session, _id: sessionId, messages: stored },
              { known, identity: ON_BEHALF_OF_READER },
            )
          ).messages;
    const onPage = new Set(
      page.flatMap((row) =>
        // Another person's failed answer is on the page without its words, and its run holds what it wrote before.
        isHidden(row) || row.reasonWithheld === true ? [] : [String(row._id)],
      ),
    );
    const shownRuns = new Set(
      openRuns.flatMap(([runId, answers]) =>
        answers.every((i) => onPage.has(String(stored[i]?._id))) ? [runId] : [],
      ),
    );
    // Of the turns given: the answer a regeneration leaves is no turn of the chat once the new one is under way.
    const givenRuns = [...shownRuns].filter((runId) =>
      rows.some((row) => isAnswer(row) && row.runId === runId),
    );
    // Past the deadline an ask still under way has not said that it got no answer.
    // What a service agent was asked about says so beside the sender's own.
    const unchecked =
      known.storeUnread === true ||
      [known, ...(known.asAgents?.values() ?? [])].some(
        (k) =>
          (k.unsettled?.size ?? 0) > 0 || (k.publishedUnread?.size ?? 0) > 0,
      ) ||
      Date.now() >= known.deadline;
    const checked = {
      shownRuns: givenRuns,
      ...(unchecked && { unchecked: true as const }),
    };

    const hidden: string[] = [];
    const shown = new Map<Row, Row>();
    stored.forEach((row, i) => {
      const seen = judged[i];
      if (!isGiven(row)) {
        const isHeldBack =
          isAnswer(row) && row.runId != null && !shownRuns.has(row.runId);
        if (seen !== undefined && isOpen(i) && !isHeldBack)
          shown.set(row, seen);
        return;
      }
      const view = seen === undefined || !isOpen(i) ? leftOut(row) : seen;
      if (isAnswer(row) && isHidden(view)) hidden.push(String(row._id));
      shown.set(row, view);
    });
    const givenBy = (rows: Row[]): Promise<SourcesGiven> =>
      sourcesGivenBy(
        viewer,
        stored,
        rows.flatMap((row) => shown.get(row) ?? []),
        {
          ownerId,
          deadline: known.deadline,
          ...(agentChat && { agentChat, agentKey }),
        },
      );
    if (!cut.textOnly) {
      const given = await givenBy(rows);
      return {
        given: named(
          await picksGiven(
            filters,
            rows.length === stored.length
              ? given
              : withSourcesLeft(
                  given,
                  await givenBy(stored.slice(rows.length)),
                ),
          ),
        ),
        ...checked,
        through,
      };
    }

    // The rows given name no sender, so they are kept; every other names its own, and becomes a stub. These turns are
    // pinned to the run and journaled, read again after any reader check would be stale: no card option that names a
    // record goes into them.
    const turns = formatPreviousConversations(
      rows.map((row) => ({
        ...(isGiven(row) ? (shown.get(row) ?? leftOut(row)) : row),
        senderId: isGiven(row) ? undefined : authorOf(row),
      })),
      NO_RECORD_OPTIONS,
    );
    const ownTurns = answersOnlyTurns(
      JSON.parse(JSON.stringify(turns)) as Array<Record<string, unknown>>,
    );
    return {
      withheld: {
        turns:
          actorId === ownerId
            ? ownTurns
            : ownTurns.map((turn) => ({
                ...turn,
                sender: historySender(actorId),
              })),
        key: createHash('sha256')
          .update(JSON.stringify([[...cut.lost].sort(), hidden.sort()]))
          .digest('hex')
          .slice(0, 32),
      },
      given: named(await picksGiven(filters, givenBy(rows.filter(isGiven)))),
      ...checked,
      through,
    };
  };

/** The rows before the turn that `leaving`, its answer, belongs to; every row when it is absent or not in the chat. */
function beforeTurnOf(rows: Row[], leaving: string | undefined): Row[] {
  if (leaving === undefined) return rows;
  const at = rows.findIndex((row) => String(row._id) === leaving);
  if (at === -1) return rows;
  let from = at;
  while (from > 0 && rows[from]?.messageType !== 'user_query') from -= 1;
  return rows.slice(0, from);
}

/**
 * Which of a person's own finished runs' answers their chat shows them now (`OwnAnswerCheck`), each judged with its
 * turn as a read of the chat judges it. An answer a removed source took its text from is not shown either: the chat has
 * nothing of it left to show, while the run's live frames may still be kept.
 */
export const ownAnswerCheck =
  (appConfig: () => AppConfig): OwnAnswerCheck =>
  async ({ orgId, userId, answers }) => {
    const repo = getConversationRepository();
    const runIds = new Set(answers.map((answer) => answer.runId));
    const labels = await repo.listMessagesOfRuns(
      orgId,
      [...new Set(answers.map((answer) => answer.sessionId))],
      [...runIds],
    );
    const agentOf = new Map(answers.map((a) => [a.sessionId, a.agentKey]));
    const present = labels.filter(
      (row) =>
        row.runId !== undefined &&
        runIds.has(row.runId) &&
        row.removedAt == null &&
        row.seq !== undefined,
    );
    const absent = new Set(runIds);
    for (const { runId } of present)
      if (runId !== undefined) absent.delete(runId);
    const found = await Promise.all(
      present.map(async (row) => {
        const [read] = await repo.listMessages(row.sessionId, {
          orgId,
          maxSeq: row.seq,
          order: 'desc',
          limit: 1,
          withCitations: true,
        });
        return read !== undefined && read.dto._id === row._id ? [read.dto] : [];
      }),
    );
    const rows = found
      .flat()
      .filter(
        (row) => (row as { sourceRemoved?: unknown }).sourceRemoved !== true,
      );
    const known = newReadable();
    // One for all the chats: they are read one after another.
    known.deadline = Date.now() + HISTORY_CHECK_MS;
    const viewer = viewerOf(userId, orgId);
    const shown = new Set<string>();
    for (const sessionId of new Set(rows.map((row) => row.sessionId))) {
      const chat = await repo.findHarnessSession(sessionId, orgId);
      // Not a chat of this org: nothing of it is shown.
      if (chat === null) continue;
      const agentKey = agentOf.get(sessionId);
      const seen = await redactWithTurns(
        appConfig(),
        viewer,
        rows.filter((row) => row.sessionId === sessionId),
        (row) => messageActor(row, chat.session.userId),
        { known, ...(agentKey !== undefined && { agentChat: true, agentKey }) },
      );
      for (const row of seen) {
        if (row.runId !== undefined && !isHidden(row as unknown as Row))
          shown.add(row.runId);
      }
    }
    return { shown, absent };
  };

/** One check of what a running answer cites gives up after this. */
const LIVE_CHECK_MS = 5000;

/** Those of `recordIds` a read of the chat would count as open to `viewer`: theirs to open, or published to them. */
const openTo = async (
  appConfig: AppConfig,
  viewer: Viewer,
  recordIds: readonly string[],
): Promise<ReadonlySet<string>> => {
  const { ids, published } = await readableRecordIds(
    appConfig,
    viewer,
    [...recordIds],
    [],
    newReadable(),
    LIVE_CHECK_MS,
  );
  return new Set(
    recordIds.filter((id) => ids.has(id) || published?.has(id) === true),
  );
};

/** `OwnSourceCheck` as a read of the chat answers it. What could not be checked is left out. */
export const ownSourceCheck =
  (appConfig: () => AppConfig): OwnSourceCheck =>
  ({ orgId, userId, recordIds }) =>
    openTo(appConfig(), viewerOf(userId, orgId), recordIds);

/** `OwnBroughtCheck` as a read of the chat answers it. */
export const ownBroughtCheck: OwnBroughtCheck = ({
  orgId,
  userId,
  sessionId,
}) => broughtBy(viewerOf(userId, orgId), sessionId, LIVE_CHECK_MS);

/** What `viewer`, the asker of a turn, can open of the sources its answer in `sessionId` names, for the turn's own stream. */
export const liveSourcesFor = (
  appConfig: AppConfig,
  viewer: Viewer,
  sessionId: string,
): LiveSources =>
  new LiveSources(
    (recordIds) => openTo(appConfig, viewer, recordIds),
    () => broughtBy(viewer, sessionId, LIVE_CHECK_MS),
  );
