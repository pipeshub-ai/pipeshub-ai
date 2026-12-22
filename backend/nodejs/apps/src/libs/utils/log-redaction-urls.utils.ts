/**
 * Where a URL starts and ends in logged text, and whether the parsers agree
 * about its host. Kept in step with `url_spans`, `url_end` and
 * `is_ambiguous_url` in backend/python/app/utils/url_redaction.py.
 *
 * A browser ends the authority (RFC 3986) at the first `/`, `?`, `#` or `\`.
 * A lenient parser (curl, requests) reads the last `@` of the whole remainder
 * as the end of the user info, so a `/`, `?` or `#` inside a user name or
 * password moves the host. When the two readings put the host in different
 * places, no pass that keeps part of the URL can tell what is a password, and
 * the whole URL is replaced.
 */

export const REDACTED_URL = '<redacted-url>';

/** Counts the work a scan does, so a test can bound it without a clock. */
export interface WorkTally {
  /** Characters examined by the trim of a URL's end. */
  trimmed: number;
  /** Binary searches made for an `@` inside a query. */
  searches: number;
}

const SENTENCE_PUNCTUATION = new Set(['.', ',', ';', ':', '!', '?']);
const QUOTES = new Set(["'", '"']);
const CLOSERS: Readonly<Record<string, string>> = {
  ']': '[',
  ')': '(',
  '}': '{',
  '>': '<',
};
const SCHEME_CHAR = /[a-z0-9+.-]/i;
const MAX_SCHEME_LENGTH = 32;

/**
 * Where `url` ends once trailing quotes, sentence punctuation and closers that
 * no opener inside it balances are cut. The bracket counts are taken once and
 * the cut is one pass from the end, so it is linear.
 */
export function urlEnd(url: string, tally?: WorkTally): number {
  const counts = new Map<string, number>();
  for (const ch of url) counts.set(ch, (counts.get(ch) ?? 0) + 1);
  const closed = new Map<string, number>(
    Object.keys(CLOSERS).map((c) => [c, counts.get(c) ?? 0]),
  );
  let end = url.length;
  if (tally) tally.trimmed += url.length;
  while (end > 0) {
    if (tally) tally.trimmed += 1;
    const c = url.charAt(end - 1);
    const opener = CLOSERS[c];
    if (SENTENCE_PUNCTUATION.has(c) || QUOTES.has(c)) {
      end -= 1;
    } else if (
      opener !== undefined &&
      (closed.get(c) ?? 0) > (counts.get(opener) ?? 0)
    ) {
      closed.set(c, (closed.get(c) ?? 0) - 1);
      end -= 1;
    } else {
      break;
    }
  }
  return end;
}

/**
 * `[start, end)` of the URL in each whitespace-separated word of `text`. A URL
 * runs from its scheme to the end of the word, less trailing quotes,
 * punctuation and closers that no opener in it balances. Nothing inside the
 * word ends it, so a quote, a `)` or a `](` in a password or token stays part
 * of the URL and is redacted with it. Linear.
 *
 * With `asOneWord` the whole text is one word: a value that is one URL may
 * hold whitespace in its password (`user:correct horse@host`), and cutting it
 * there would leave the rest in the log.
 */
export function urlSpans(
  text: string,
  tally?: WorkTally,
  asOneWord = false,
): Array<[number, number]> {
  const spans: Array<[number, number]> = [];
  for (const wordMatch of text.matchAll(asOneWord ? /[\s\S]+/g : /\S+/g)) {
    const word = wordMatch[0];
    const base = wordMatch.index;
    let pos = 0;
    for (;;) {
      const sep = word.indexOf('://', pos);
      if (sep === -1) break;
      let start = sep;
      while (
        start > Math.max(pos, sep - MAX_SCHEME_LENGTH) &&
        SCHEME_CHAR.test(word.charAt(start - 1))
      ) {
        start -= 1;
      }
      pos = sep + 3;
      const end = start + urlEnd(word.slice(start), tally);
      if (end > sep) {
        spans.push([base + start, base + end]);
        break;
      }
    }
  }
  return spans;
}

const SCHEME_SEPARATOR = /^[a-z][a-z0-9+.-]*:\/\//i;
// Its colons (and zone id) are not a user:password.
const IPV6_LITERAL = /\[[^[\]/?#\s]*\]/g;
// A raw or percent-encoded `@`.
const AT = /@|%(?:25)*40/gi;
const PAIR_SEPARATOR = /[?&;#]/g;
const IPV6_HOST = /^\[(?:[0-9a-f:.]+(?:%[\w.~%-]+)?|v[0-9a-f]+\.[\w.~:-]+)\]$/i;

/** The first index in sorted `values` that is `>= target`. */
function lowerBound(
  values: number[],
  target: number,
  tally?: WorkTally,
): number {
  if (tally) tally.searches += 1;
  let lo = 0;
  let hi = values.length;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if ((values[mid] as number) < target) lo = mid + 1;
    else hi = mid;
  }
  return lo;
}

const indexesOf = (text: string, pattern: RegExp): number[] =>
  Array.from(text.matchAll(pattern), (m) => m.index);

/**
 * Whether the text after the authority holds an `@` that a lenient parser
 * reads as the end of the user info. Linear: the facts about the text before
 * each `@` are taken once, and each `@` is checked with a binary search.
 */
function userinfoAtBeyond(
  rest: string,
  authorityLength: number,
  tally?: WorkTally,
): boolean {
  const masked = rest.replace(IPV6_LITERAL, (m) => ' '.repeat(m.length));
  const firstColon = masked.indexOf(':');
  const authorityHasColon = firstColon !== -1 && firstColon < authorityLength;
  const queryAt = [rest.indexOf('?'), rest.indexOf('#')].filter(
    (i) => i !== -1,
  );
  const firstQuery = queryAt.length > 0 ? Math.min(...queryAt) : rest.length;
  const separators = indexesOf(rest, PAIR_SEPARATOR);
  const equals = indexesOf(rest, /=/g);
  const at = new RegExp(AT.source, 'gi');
  at.lastIndex = authorityLength;
  for (let m = at.exec(rest); m !== null; m = at.exec(rest)) {
    const i = m.index;
    if (i < firstQuery) {
      // `medium.com/@alice`: a name in the path, not a credential.
      if (firstColon === -1 || firstColon > i) continue;
      return true;
    }
    if (!authorityHasColon) {
      const sep = separators[lowerBound(separators, i, tally) - 1];
      const next = lowerBound(equals, (sep ?? 0) + 2, tally);
      // `?email=a@b.com`: the `@` is inside a value.
      if (next < equals.length && (equals[next] as number) < i) continue;
    }
    return true;
  }
  return false;
}

/**
 * Whether `url` has an authority whose host the readings disagree on, or
 * whose host or port is not one (a non-numeric port, a `%` in the host, a `\`
 * in the authority, a bracket that is not an IPv6 literal). Then:
 *
 * - a later `@` could end the user info, unless it is a path `@name` with no
 *   `:` before it, or sits inside a `name=value` query pair and the authority
 *   has no `:`. So `user:pw/x@host`, `token?x@host`, `host:8080/a@b` and
 *   `user:1234?email=a@host` are ambiguous; `medium.com/@alice` and
 *   `host/p?email=a@b.com` are not.
 */
export function isAmbiguousUrl(url: string, tally?: WorkTally): boolean {
  const opening = SCHEME_SEPARATOR.exec(url);
  if (!opening) return false;
  const rest = url.slice(opening[0].length);
  const netlocEnd = rest.search(/[/?#]/);
  const netloc = netlocEnd === -1 ? rest : rest.slice(0, netlocEnd);
  if (netloc === '') return false;
  if (netloc.includes('[') !== netloc.includes(']')) return true;
  const authorityEnd = rest.search(/[/?#\\]/);
  const authorityLength = authorityEnd === -1 ? rest.length : authorityEnd;
  if (authorityLength !== netloc.length) return true;
  if (userinfoAtBeyond(rest, authorityLength, tally)) return true;

  const hostinfo = netloc.slice(netloc.lastIndexOf('@') + 1);
  if (hostinfo.startsWith('[')) {
    const close = hostinfo.indexOf(']');
    if (close === -1 || !IPV6_HOST.test(hostinfo.slice(0, close + 1))) {
      return true;
    }
    const port = hostinfo.slice(close + 1);
    return (
      (port !== '' && port !== ':' && !/^:[0-9]{1,5}$/.test(port)) ||
      Number(port.slice(1)) > 65535
    );
  }
  const colon = hostinfo.indexOf(':');
  const host = colon === -1 ? hostinfo : hostinfo.slice(0, colon);
  if (host.includes('%')) return true;
  if (colon === -1) return false;
  const port = hostinfo.slice(colon + 1);
  return port !== '' && (!/^[0-9]+$/.test(port) || Number(port) > 65535);
}

/**
 * `text` with each URL whose host the readings disagree on replaced. A
 * `value` (a logged `url` field) is one word, so nothing in it ends a URL but
 * its end; free text is cut into words at whitespace.
 */
export function redactAmbiguousUrls(text: string, asValue = false): string {
  if (!text.includes('://')) return text;
  let out = '';
  let last = 0;
  for (const [start, end] of urlSpans(text, undefined, asValue)) {
    if (!isAmbiguousUrl(text.slice(start, end))) continue;
    out += `${text.slice(last, start)}${REDACTED_URL}`;
    last = end;
  }
  return last === 0 ? text : `${out}${text.slice(last)}`;
}
