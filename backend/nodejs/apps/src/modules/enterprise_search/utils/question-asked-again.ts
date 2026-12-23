import {
  BadRequestError,
  UnprocessableEntityError,
} from '../../../libs/errors/http.errors';
import { getConversationRepository } from '../../../libs/repositories/conversation';
import type {
  ChatSessionDto,
  MessageDto,
} from '../../../libs/repositories/conversation/types';
import { isValidId } from '../../../libs/repositories/ids';
import type { CallerIdentity } from '../../../libs/types/caller-identity';
import { turnDatesOf } from '../../../libs/validators/turn-dates';
import type {
  AskedAgain,
  AskedAgainFor,
} from '../../agent-harness/ports/asked-again';
import {
  answersACard,
  idOf,
  withoutQuote,
  type ReaderRow,
} from '../services/conversation/privacy/visibility';
import { compareAskerOf, compareRowsFor } from './fork-conversation';
import { chosenFiltersOf, SCOPE_KEYS } from './stored-scope';

type Filters = Record<string, unknown>;
type Source = { id?: unknown; redacted?: unknown } | null;

/** The words the search answers with when nothing in a selection can be searched (`SELECTION_EMPTY_MESSAGE`). */
const SELECTION_EMPTY_MESSAGE =
  'Nothing in your selection is available to search. The items may have been removed, or you may no longer have access to them.';

const nothingToAsk = (): BadRequestError =>
  new BadRequestError('No user query found to regenerate response');

const listOf = (filters: Filters, key: string): unknown[] | undefined =>
  Array.isArray(filters[key]) ? (filters[key] as unknown[]) : undefined;

/** The id of a source that is open; one stored or shown without its id is closed. */
const openId = (source: Source): string | undefined =>
  source !== null &&
  source.redacted !== true &&
  typeof source.id === 'string' &&
  source.id !== ''
    ? source.id
    : undefined;

const sourcesOf = (filters: Filters): Source[] =>
  SCOPE_KEYS.flatMap((key) => (listOf(filters, key) ?? []) as Source[]);

/**
 * What a question asked again searches: the open ones of the sources it was asked with, and the people it was asked
 * about. What the request names of these is left out; a question asked with none goes with the request's. Ids an
 * edition added to the request for its own search stay (`chosenFiltersOf`).
 */
function scopeOf(sent: Filters, stored: Filters, shown: Filters): Filters {
  let scope: Filters = { ...sent };
  if (sourcesOf(stored).length > 0) {
    if (!sourcesOf(shown).some((source) => openId(source) !== undefined))
      throw new UnprocessableEntityError(SELECTION_EMPTY_MESSAGE);
    const chosen = chosenFiltersOf(sent);
    for (const key of SCOPE_KEYS) {
      const picked = listOf(chosen, key) ?? [];
      const added = (listOf(sent, key) ?? []).filter(
        (id) => !picked.includes(id),
      );
      const asked = listOf(shown, key) as Source[] | undefined;
      if (asked === undefined && added.length === 0) {
        const { [key]: _left, ...rest } = scope;
        scope = rest;
      } else
        scope[key] = [
          ...(asked ?? []).flatMap((source) => openId(source) ?? []),
          ...added,
        ];
    }
  }
  const people = listOf(stored, 'people') as Filters[] | undefined;
  if (people?.length)
    scope.people = people.map(({ labels: _labels, ...clause }) => clause);
  return scope;
}

/** The picks a question is asked again with: a closed one is not given to its run, so it is not stored as one of them. */
const openPicksOf = (shown: Filters): Filters =>
  Object.fromEntries(
    Object.entries(shown).map(([key, value]) => [
      key,
      (SCOPE_KEYS as readonly string[]).includes(key) && Array.isArray(value)
        ? (value as Source[]).filter((source) => openId(source) !== undefined)
        : value,
    ]),
  );

/**
 * A stored question as `asker` may ask it again: another person's as the page shows it to them, without the excerpt it
 * quotes, without the sources and references they can't open, its files as the page gives them. Undefined for their own
 * question with no closed source: it is asked as stored. Refused when nothing of it is left to ask, when it answers a
 * card for its author, and when none of its sources is open. `ownWords`: the asker gives the words, as an edit does.
 */
export async function questionAskedAgain(
  asker: { userId: string; orgId: string },
  session: ChatSessionDto,
  question: MessageDto,
  filters: Filters,
  {
    identity,
    ownWords = false,
  }: { identity?: CallerIdentity; ownWords?: boolean } = {},
): Promise<AskedAgain | undefined> {
  const row = question as unknown as ReaderRow;
  const ownerId = idOf(session.initiator) ?? idOf(session.userId);
  const stored = (question.appliedFilters ?? {}) as Filters;
  let shown = question;
  if (compareAskerOf(row, ownerId) !== asker.userId) {
    if (answersACard(row)) throw nothingToAsk();
    const [view] = await compareRowsFor(
      session,
      [{ dto: question }],
      ownerId,
      asker,
      identity,
    );
    if (
      view === undefined ||
      (view.dto as { foreignTurn?: unknown }).foreignTurn === true
    )
      throw nothingToAsk();
    shown = withoutQuote(view.dto);
    if (!ownWords && shown.content.trim() === '') throw nothingToAsk();
  } else if (
    sourcesOf(stored).every((source) => openId(source) !== undefined)
  ) {
    return undefined;
  }
  const applied = shown.appliedFilters as unknown as Filters | undefined;
  const dates = turnDatesOf(stored);
  return {
    questionId: question._id,
    query: shown.content,
    ...(applied != null && { appliedFilters: openPicksOf(applied) }),
    attachments: (shown.attachments ?? []) as unknown as Filters[],
    filters: scopeOf(filters, stored, applied ?? {}),
    ...(Object.keys(dates).length > 0 && { dates }),
  };
}

/** `questionAskedAgain` for the question an answer of a chat answers, as an admission asks for it. */
export const askedAgainFor: AskedAgainFor = async (
  { authorization, ...asker },
  { sessionId, agentKey, answerId },
  filters,
) => {
  if (!isValidId(sessionId) || !isValidId(answerId)) return undefined;
  const repo = getConversationRepository();
  const [session, answer] = await Promise.all([
    repo.findLive(
      agentKey === undefined ? { kind: 'chat' } : { kind: 'agent', agentKey },
      sessionId,
      asker.orgId,
    ),
    repo.findMessage(sessionId, asker.orgId, answerId),
  ]);
  if (session === null || answer === null) return undefined;
  const [row] = await repo.listMessages(sessionId, {
    orgId: asker.orgId,
    messageTypes: ['user_query'],
    maxSeq: answer.seq - 1,
    order: 'desc',
    limit: 1,
    withSenders: true,
  });
  if (row === undefined) return undefined;
  const ownerId = idOf(session.initiator) ?? idOf(session.userId);
  // Only the owner asks another person's question again: anyone else is refused where the turn is admitted.
  if (
    ownerId !== asker.userId &&
    compareAskerOf(row.dto, ownerId) !== asker.userId
  )
    return undefined;
  return questionAskedAgain(asker, session, row.dto, filters, {
    identity: {
      ...asker,
      authHeaders: authorization === undefined ? {} : { authorization },
      requestKey: {},
    },
  });
};
