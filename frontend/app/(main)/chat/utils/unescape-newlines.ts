/** What the scan stops at: an escaped newline or backtick, a fence at the start of a line, a run of backticks, maths. */
const TOKEN =
  /\\n|\\`|(?<=^|\n|\\n)[ \t>]*(?:(?:[-*+]|\d+[.)])[ \t]+)*(`{3,}|~{3,})|`+|\$\$|\\[([]/g;

/**
 * Finds the next match of a pattern at or after a position. Positions only move forward, so a match still ahead (or
 * none at all) is reused, and many openers that never close do not each search the rest of the text again.
 */
function forwardFinder(text: string) {
  const found = new Map<string, { start: number; end: number }>();
  return (pattern: string, from: number) => {
    const known = found.get(pattern);
    if (known && known.start >= from) return known;
    const regex = new RegExp(pattern, 'g');
    regex.lastIndex = from;
    const match = regex.exec(text);
    const next = match
      ? { start: match.index, end: regex.lastIndex }
      : { start: Infinity, end: text.length };
    found.set(pattern, next);
    return next;
  };
}

/**
 * `text` with an escaped newline (the two characters `\n`) made a real one, except where the answer means it literally:
 * in a fenced code block, an inline code span, and `$$…$$`, `\(…\)`, `\[…\]` maths (`\nabla`, `\neq`). One still being
 * written runs to the end of the text. A code block whose own line breaks arrived escaped is unescaped as a whole.
 */
export function unescapeNewlines(text: string): string {
  if (!text.includes('\\n')) return text;

  const next = forwardFinder(text);
  const token = new RegExp(TOKEN);
  let out = '';
  let copied = 0;
  let match: RegExpExecArray | null;

  while ((match = token.exec(text))) {
    const start = match.index;
    const after = token.lastIndex;
    const fence = match[1];
    const opener = fence ?? match[0];
    let end = after;

    if (opener === '\\n') {
      out += `${text.slice(copied, start)}\n`;
      copied = after;
      continue;
    }
    if (opener === '\\`') continue;

    const realBreak = next('\\n', after).start;
    const escapedBreak = next('\\\\n', after).start;
    const infoEnd = Math.min(realBreak, escapedBreak);

    if (fence && (fence[0] === '~' || next('`', after).start > infoEnd)) {
      const escaped = escapedBreak < realBreak;
      const lineBreak = escaped ? '\\\\n' : '\\n';
      end = next(`${lineBreak}[ \\t>]*${fence}${fence[0]}*[ \\t]*(?=\\\\n|\\n|$)`, after).end;
      if (escaped) {
        out += text.slice(copied, end).replace(/\\n/g, '\n');
        copied = end;
      }
    } else if (opener === '$$') {
      end = next('\\$\\$', after).end;
    } else {
      const isCode = opener[0] === '`';
      const closer = isCode
        ? `(?<!\`)${opener}(?!\`)`
        : opener === '\\('
          ? '\\\\\\)'
          : '\\\\\\]';
      const close = next(closer, after);
      const paragraphEnd = next('\\n\\n', after).start;
      if (close.start < paragraphEnd) end = close.end;
      else if ((isCode ? realBreak : paragraphEnd) === Infinity) end = text.length;
    }
    token.lastIndex = end;
  }

  return out + text.slice(copied);
}
