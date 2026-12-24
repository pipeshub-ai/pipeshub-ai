import type { MessagePart } from '../types';
import { stripAnswerMarkers } from './parse-download-markers';

/** Parts that paint no row among the steps: the answer shows them above its steps. */
export const isRowless = (part: MessagePart) =>
  part.type === 'plan' || part.type === 'notice' || part.type === 'context_compacted';

/**
 * The answers a run gave before its last one, each followed by the message that asked for more, in order. A run takes
 * a message right after a text only when that text would have ended it; a message taken after a step is left out.
 */
export function earlierReplies(parts: MessagePart[]): MessagePart[] {
  const found: MessagePart[] = [];
  let answer: MessagePart | null = null;
  let answered = false;
  for (const part of parts) {
    if (part.type === 'reasoning' || isRowless(part)) continue;
    if (part.type === 'user_input' && part.consumed !== false && (answer || answered)) {
      if (answer) found.push(answer);
      found.push(part);
      answer = null;
      answered = true;
      continue;
    }
    answered = false;
    answer = part.type === 'text' && !part.isFinal && part.content?.trim() ? part : null;
  }
  return found;
}

export const CONFIDENCE_TRAILER_RE = /(?:\n*-{3,}\s*\n)?\s*Confidence:\s*(?:Very High|High|Medium|Low)\s*$/i;

/** An earlier answer's own words, without what the server adds for itself. */
export function earlierReplyText(part: MessagePart): string {
  return stripAnswerMarkers(part.content ?? '').replace(CONFIDENCE_TRAILER_RE, '');
}

/** Everything the run answered, in order, `last` at the end, as a copy or an export takes it: no message added between. */
export function allReplies(parts: MessagePart[] | undefined, last: string): string {
  const earlier = earlierReplies(parts ?? []).filter((part) => part.type === 'text').map((part) => earlierReplyText(part).trim());
  return [...earlier, last].filter((text) => text.trim() !== '').join('\n\n');
}
