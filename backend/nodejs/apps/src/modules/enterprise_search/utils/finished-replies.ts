/** What the rule reads of a part of a run's transcript. */
interface TranscriptPart {
  type?: string;
  content?: unknown;
  consumed?: boolean;
}

/** Parts that say something about the run and are no step of it: a reply they follow stays the reply. */
const NOT_A_STEP: ReadonlySet<string | undefined> = new Set([
  'reasoning',
  'plan',
  'notice',
  'context_compacted',
]);

/** A message added to a run that the run took; one it never took reached no model. */
export const isTakenInput = (
  part: { type?: string; consumed?: boolean } | null,
): boolean => part?.type === 'user_input' && part.consumed !== false;

/** What the run answered in `piece`, its parts between two messages: the last text, when no step follows it. */
export const replyIn = <P extends TranscriptPart>(
  piece: ReadonlyArray<P | null>,
): P | undefined => {
  let reply: P | undefined;
  for (const part of piece) {
    if (part === null || NOT_A_STEP.has(part.type)) continue;
    if (part.type !== 'text') reply = undefined;
    else if (typeof part.content === 'string' && part.content.trim() !== '')
      reply = part;
  }
  return reply;
};

/**
 * The replies a run finished before its last one, each followed by the message added next, in order. A message taken
 * after a step has no reply before it. What the run said between its steps is no reply. The last reply is the
 * answer's own text (`isFinal`) and not among them.
 *
 * The web app draws what a run replied by the same rule (`earlier-replies.ts`), but leaves a message taken after a step
 * among the steps.
 */
export const finishedReplies = <P extends TranscriptPart>(
  parts: ReadonlyArray<P | null>,
): P[] => {
  const found: P[] = [];
  let piece: Array<P | null> = [];
  for (const part of parts) {
    if (part === null || !isTakenInput(part)) {
      piece.push(part);
      continue;
    }
    const reply = replyIn(piece);
    if (reply !== undefined) found.push(reply);
    found.push(part);
    piece = [];
  }
  return found;
};

/** A finished reply, or a message added after it, as a copy of the answer keeps it. */
export interface EarlierPart {
  type: 'text' | 'user_input';
  content: string;
  messageSeq?: number;
  /** `user_input`: who added the message, when the copy's owner did not. */
  askedBy?: string;
}

/** The parts after the last message the run took: where its last reply is. */
export const afterLastInput = <P extends TranscriptPart>(
  parts: ReadonlyArray<P | null>,
): Array<P | null> =>
  parts.slice(parts.map(isTakenInput).lastIndexOf(true) + 1);
