/**
 * Normalizes assistant markdown before `ReactMarkdown` runs.
 *
 * Backend citation links use `[N](…/record/…/preview#blockIndex=…)` for internal
 * citations and `[N](https://…)` for web search citations.
 * If left as-is, remark parses them as normal links, so inline citation chips never run.
 * Stripping the URL leaves `[N]` (or `[[N]]`) for `AnswerContent` to resolve.
 *
 * During streaming the LLM may emit `[source](refN)` or `[source](https://refN.xyz)`
 * instead of `[N](url)`.  The backend normalises these in persisted parts, but
 * narration text flushed mid-stream retains the raw form.  Additional passes
 * convert those to `[N]` with provisional numbering so the citation-badge
 * pipeline can render them immediately.
 *
 * A link text that is part of the sentence (a ticket id, a document's name) stays
 * before its number, as the backend keeps it (`app/utils/citations.py`
 * `citation_link_label`): `[NW-118](ref3)` → `NW-118 [1]`.
 */

/** Link text that only marks a citation: the number replaces it. Mirrors the backend's rule. */
const GENERIC_LINK_TEXT =
  /^(?:(?:sources?|src|citations?|cite|references?|link|fonte|fonti|fuentes?|quellen?|zdroje?|स्रोत|출처|来源|來源|出处|出處)(?:\s*#)?(?:\s*\d+)?|ref\s*\d*|\[?\^?\d+\]?|https?:\/\/\S*)?$/i;

/** The words of a citation's link text the reader keeps: none when it only marks the citation. */
export function citationLinkLabel(linkText: string): string {
  const text = linkText.trim();
  return GENERIC_LINK_TEXT.test(text) ? '' : text;
}

/** Digits that are part of the sentence, not a source's number: "527", "2024", "1,250". Mirrors `_FIGURE_RE`. */
const FIGURE = /^(?:\d{3,}|\d{1,3}(?:,\d{3})+)$/;
const REF_TARGET = /^(?:https?:\/\/)?ref\d/i;
/** The number of each ref a target names: 7 for `ref7` and `https://ref7.xyz`, none for an id such as `ref2024abcd`. */
const REF_NUMBER = /(?<!\w)ref(\d+)(?![\w-])/gi;

/**
 * Tells whether a link's text in `content` is a figure of the sentence ("closed [527](ref1) tickets") and not a
 * citation number. Mirrors the backend's `is_citation_label`: one or two digits, and a source's own number, are
 * citations. Only the model's own refs are asked about: a number on a page's URL was written by the server. So was
 * badge 100 on a ref, but badges count from 1 without a gap and a figure does not.
 */
export function figureReader(content: string): (linkText: string, target: string) => boolean {
  let badges: Set<string> | undefined;
  const isBadge = (number: string): boolean => {
    if (!badges) {
      const numbers = new Set([...content.matchAll(/\[(\d+)\]\(/g)].map((m) => m[1]));
      badges = new Set();
      for (let n = 1; numbers.has(String(n)); n += 1) badges.add(String(n));
    }
    return badges.has(number);
  };
  return (linkText, target) => {
    const text = linkText.trim();
    if (!FIGURE.test(text) || !REF_TARGET.test(target.trim())) return false;
    return ![...target.matchAll(REF_NUMBER)].some((m) => m[1] === text) && !isBadge(text);
  };
}

function labelled(label: string, badge: string): string {
  return label ? `${label} ${badge}` : badge;
}

/**
 * A markdown link target `(…)`. One level of balanced parentheses is allowed, as in
 * `(https://en.wikipedia.org/wiki/Python_(programming_language))`; stopping at the first `)`
 * would leave the rest of the URL in the answer as text.
 */
const TARGET_CHAR = String.raw`(?:[^()\n]|\([^()\n]*\))`;
export const LINK_TARGET = String.raw`\(` + TARGET_CHAR + String.raw`*\)`;

const NUMBERED_CITATION_LINK = new RegExp(String.raw`(\[{1,2})(\d+)(\]{1,2})\s*(` + LINK_TARGET + ')', 'g');
const TINY_REF_LINK = new RegExp(
  String.raw`\[([^\]]*)\]\s*\((?:https?:\/\/)?(ref(\d+))(?:\.xyz\/?)?` + TARGET_CHAR + String.raw`*\)`,
  'g',
);
const RECORD_LINK = new RegExp(
  String.raw`\[([^\]]*)\]\s*\(` + TARGET_CHAR + String.raw`*?\/record\/([a-f0-9-]+)` + TARGET_CHAR + String.raw`*\)`,
  'g',
);

export function processMarkdownContent(content: string): string {
  if (!content) return '';

  const seen = new Map<string, number>();
  const isFigure = figureReader(content);

  return (
    content
      // Strip ALL numbered citation links [N](url) / [[N]](url) → [N] / [[N]]. A figure is left for the next pass.
      .replace(NUMBERED_CITATION_LINK, (whole: string, open: string, number: string, close: string, paren: string) =>
        open === '[' && isFigure(number, paren.slice(1, -1)) ? whole : `${open}${number}${close}`,
      )
      // Convert citation links using tiny-ref URLs [source](refN) or
      // [source](https://refN.xyz) → [N].  The LLM always receives tiny refs
      // (TINY_URL_THRESHOLD=0), so this is the primary streaming-narration path.
      .replace(
        TINY_REF_LINK,
        (match: string, linkText: string, _refFull: string, refNum: string) => {
          const key = `ref${refNum}`;
          if (!seen.has(key)) {
            seen.set(key, seen.size + 1);
          }
          const target = match.slice(match.indexOf('(', linkText.length + 2) + 1, -1);
          const label = isFigure(linkText, target) ? linkText.trim() : citationLinkLabel(linkText);
          return labelled(label, `[${seen.get(key)}]`);
        },
      )
      // Convert citation links using full record URLs [source](/record/…) → [N].
      // Fallback for when TINY_URL_THRESHOLD is raised above 0.
      .replace(
        RECORD_LINK,
        (_match: string, linkText: string, recordId: string) => {
          if (!seen.has(recordId)) {
            seen.set(recordId, seen.size + 1);
          }
          return labelled(citationLinkLabel(linkText), `[${seen.get(recordId)}]`);
        },
      )
      // Clean up trailing whitespace but preserve structure
      .trim()
  );
}
