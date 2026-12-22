/**
 * What an answer may hold a literal backslash-n in, on purpose: a fenced code block (its opening line ended by a real
 * line break, so a block that arrived escaped as a whole is still read), an inline code span, and `$$…$$`, `\(…\)`,
 * `\[…\]` maths (`\nabla`, `\neq`). One still being written runs to the end of the text.
 */
const LITERAL = new RegExp(
  [
    String.raw`(?<=^|\n)[ \t>]*(?:(?:[-*+]|\d+[.)])[ \t]+)*(\`{3,}|~{3,})(?:(?!\\n)[^\n\`])*\n[\s\S]*?(?:\n[ \t>]*\1|$)`,
    '(?<!`)``(?!`)[^\\n]*?(?:(?<!`)``(?!`)|$)',
    '(?<!`)`(?!`)[^`\\n]*(?:`|$)',
    String.raw`\$\$[\s\S]*?(?:\$\$|$)`,
    String.raw`\\\((?:(?!\n\n)[\s\S])*?(?:\\\)|$)`,
    String.raw`\\\[(?:(?!\n\n)[\s\S])*?(?:\\\]|$)`,
    String.raw`\\n`,
  ].join('|'),
  'g',
);

/** `text` with an escaped newline (the two characters `\n`) made a real one, except where the answer means it literally. */
export function unescapeNewlines(text: string): string {
  if (!text.includes('\\n')) return text;
  return text.replace(LITERAL, (match) => (match === '\\n' ? '\n' : match));
}
