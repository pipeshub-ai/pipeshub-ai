import type { TurnDateKey } from '../../../libs/validators/turn-dates';

/** The question of an answer someone asks again, as they may take it (`AskedAgainFor`). */
export interface AskedAgain {
  /** The stored question this was made from: only that one is asked again. */
  questionId: string;
  /** Its words, as the page shows them to whoever asks again. */
  query: string;
  /** Its sources, as the page shows them: a closed one without its name and id. */
  appliedFilters?: Record<string, unknown>;
  attachments: Array<Record<string, unknown>>;
  /** What the run searches: never wider than the question was asked. */
  filters: Record<string, unknown>;
  /** The date bounds the question was asked with, when it had any. */
  dates?: Partial<Record<TurnDateKey, string>>;
}

/**
 * The question behind `answerId` as `asker` may ask it again. Undefined when it is asked as stored: the asker's own,
 * with every source open to them; and when it is not theirs to ask again, which admission decides. Throws the refusal
 * when nothing of it is left to ask, or none of its sources is open to them.
 */
export type AskedAgainFor = (
  asker: { userId: string; orgId: string; authorization?: string },
  answer: { sessionId: string; agentKey?: string; answerId: string },
  /** The filters the request names. */
  filters: Record<string, unknown>,
) => Promise<AskedAgain | undefined>;
