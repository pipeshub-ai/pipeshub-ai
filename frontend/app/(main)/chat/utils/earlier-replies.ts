import type { MessagePart } from '../types';
import type { CitationMaps } from '../components/message-area/response-tabs/citations/types';
import { buildCitationMapsFromStreaming } from '../components/message-area/response-tabs/citations/utils';
import { citedAnswer, type CitedAnswer } from './cited-answer';
import { stripAnswerMarkers } from './parse-download-markers';

/** Parts that paint no row among the steps: the answer shows them above its steps, a suggested dashboard under its text. */
export const isRowless = (part: MessagePart) =>
  part.type === 'plan' || part.type === 'notice' || part.type === 'context_compacted' ||
  part.type === 'dashboard_proposal';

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

/**
 * The answers among `earlierReplies`, by their place in it, with the chips the last answer gets. A saved answer's
 * numbers are the message's (`maps`); a live one brings the sources it was numbered with, as each answer of a run is
 * numbered on its own while it streams. A page two answers link without a stored citation is one source.
 */
export function citedEarlierReplies(replies: MessagePart[], maps: CitationMaps): Map<number, CitedAnswer> {
  const cited = new Map<number, CitedAnswer>();
  let shared = maps;
  replies.forEach((part, index) => {
    if (part.type !== 'text') return;
    const own = part.citations ? buildCitationMapsFromStreaming(part.citations) : null;
    const reply = citedAnswer(earlierReplyText(part), own ?? shared);
    if (!own) shared = reply.citationMaps;
    cited.set(index, reply);
  });
  return cited;
}

/**
 * Everything a saved run answered, in order, `last` at the end, with no message added between: as an export takes it.
 * They are numbered as the chat shows them: `last` first, so a link of its own keeps its number and an earlier answer
 * takes another one. An answer on its own stays as the server stored it. The maps hold the sources of all of them.
 */
export function allReplies(parts: MessagePart[] | undefined, last: string, maps: CitationMaps): CitedAnswer {
  const replies = earlierReplies(parts ?? []);
  if (replies.length === 0) return { text: last, citationMaps: maps };
  const final = citedAnswer(last, maps);
  const earlier = [...citedEarlierReplies(replies, final.citationMaps).values()];
  return {
    text: [...earlier, final].map((reply) => reply.text.trim()).filter(Boolean).join('\n\n'),
    citationMaps: earlier.at(-1)?.citationMaps ?? final.citationMaps,
  };
}
