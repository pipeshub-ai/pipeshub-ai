/**
 * ADR-MEM-03 D1: which memories a request needs. Pure and store-neutral: it ranks what the memory store listed,
 * so every document store recalls alike and nothing new is indexed or erased.
 */
import type { MemoryEntry } from './memory';

/** Preferences apply to requests that never mention them, so they are given without being ranked. */
export const MAX_STANDING_MEMORIES = 8;

const K1 = 1.2;
const B = 0.75;

// A name's symbols are part of it (C++, C#, Node.js); sentence punctuation is not.
const TOKEN = /[\p{L}\p{N}]+(?:[+#]+|(?:[.'’][\p{L}\p{N}]+)+)*/gu;

const STOP_WORDS: ReadonlySet<string> = new Set(
  (
    "a an and are as at be but by can could did do does for from had has have how i i'm if in into is it its " +
    'me my of on or our please so than that the their them then there these they this to us was we were what ' +
    "when where which who why will with would you your user user's"
  ).split(' '),
);

/**
 * Harman's S-stemmer (1991): plural endings only, so "RFCs" meets "RFC" and "policies" meets "policy" without the
 * over-reach of a full stemmer ("business" and "bus" stay apart).
 */
function singular(term: string): string {
  if (term.length <= 3 || !/^\p{L}+$/u.test(term) || !term.endsWith('s'))
    return term;
  if (term.endsWith('ies') && !/[ae]ies$/.test(term))
    return `${term.slice(0, -3)}y`;
  if (term.endsWith('es') && !/[aeo]es$/.test(term)) return term.slice(0, -1);
  if (!/[us]s$/.test(term)) return term.slice(0, -1);
  return term;
}

export function memoryTerms(text: string): string[] {
  const terms: string[] = [];
  for (const match of text.normalize('NFKC').toLowerCase().matchAll(TOKEN)) {
    const word = match[0].replace(/’/g, "'");
    if (STOP_WORDS.has(word)) continue;
    // A possessive names the same thing: "Meera's party" is about Meera.
    const term = singular(word.replace(/'s$/, ''));
    if (!STOP_WORDS.has(term)) terms.push(term);
  }
  return terms;
}

/** BM25 of each memory against the query, over the listed memories as the corpus; only memories that match. */
export function relevanceScores(
  entries: readonly MemoryEntry[],
  query: string,
): Map<string, number> {
  const scores = new Map<string, number>();
  const asked = new Set(memoryTerms(query));
  if (asked.size === 0 || entries.length === 0) return scores;
  const documents = entries.map((entry) => ({
    memoryId: entry.memoryId,
    terms: memoryTerms(entry.content),
  }));
  const totalTerms = documents.reduce((sum, d) => sum + d.terms.length, 0);
  const average = totalTerms > 0 ? totalTerms / documents.length : 1;
  const holding = new Map<string, number>();
  for (const { terms } of documents) {
    for (const term of new Set(terms)) {
      if (asked.has(term)) holding.set(term, (holding.get(term) ?? 0) + 1);
    }
  }
  for (const { memoryId, terms } of documents) {
    const counts = new Map<string, number>();
    for (const term of terms) {
      if (asked.has(term)) counts.set(term, (counts.get(term) ?? 0) + 1);
    }
    let score = 0;
    for (const [term, count] of counts) {
      const n = holding.get(term) ?? 0;
      const idf = Math.log(1 + (documents.length - n + 0.5) / (n + 0.5));
      score +=
        (idf * count * (K1 + 1)) /
        (count + K1 * (1 - B + (B * terms.length) / average));
    }
    if (score > 0) scores.set(memoryId, score);
  }
  return scores;
}

/**
 * The memories in the order a run should be given them: the newest standing preferences, then those the request
 * matches (best first, newer on a tie), then the rest newest first. `newest` is already newest first (the caller's
 * one recency order). Nothing is dropped, so with no match the order is the recency order, and a bound applied after
 * this never gives a run fewer memories than before.
 */
export function rankForRequest(
  newest: readonly MemoryEntry[],
  query: string,
): MemoryEntry[] {
  const standing = newest
    .filter((entry) => entry.kind === 'preference')
    .slice(0, MAX_STANDING_MEMORIES);
  const given = new Set(standing.map((entry) => entry.memoryId));
  const rest = newest.filter((entry) => !given.has(entry.memoryId));
  const scores = relevanceScores(rest, query);
  const scored = rest.map((entry, position) => ({
    entry,
    position,
    score: scores.get(entry.memoryId) ?? 0,
  }));
  const matched = scored
    .filter((item) => item.score > 0)
    .sort((a, b) =>
      b.score !== a.score ? b.score - a.score : a.position - b.position,
    )
    .map((item) => item.entry);
  const unmatched = scored
    .filter((item) => item.score === 0)
    .map((item) => item.entry);
  return [...standing, ...matched, ...unmatched];
}

/**
 * What a search finds, best match first and newest first among equals (ADR-MEM-03 D3). Scored over every memory the
 * run may find: scoring only the matches changes each term's rarity and the average length, which can reverse them.
 */
export function searchOrder(
  newest: readonly MemoryEntry[],
  query: string,
): MemoryEntry[] {
  const scores = relevanceScores(newest, query);
  return newest
    .map((entry, position) => ({
      entry,
      position,
      score: scores.get(entry.memoryId) ?? 0,
    }))
    .filter((item) => item.score > 0)
    .sort((a, b) =>
      b.score !== a.score ? b.score - a.score : a.position - b.position,
    )
    .map((item) => item.entry);
}
