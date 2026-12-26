import type { Code, InlineCode, Nodes } from 'mdast';
import { fromMarkdown } from 'mdast-util-from-markdown';

const codeIn = (node: Nodes): Array<Code | InlineCode> => {
  if (node.type === 'code' || node.type === 'inlineCode') return [node];
  return 'children' in node ? node.children.flatMap(codeIn) : [];
};

/**
 * `text` with `change` made to the words outside its code: a number in code is an index, never a citation, and a star is
 * code. The parser is the page's own, so code here is what the page shows as code. A block or span stays as it is
 * written, or is what `code` makes of it.
 */
export function outsideCode(text: string, change: (words: string) => string, code?: (node: Code | InlineCode) => string): string {
  const held: string[] = [];
  let words = '';
  let at = 0;
  for (const node of codeIn(fromMarkdown(text))) {
    const { start, end } = node.position;
    const before = text.slice(at, start.offset);
    // A block that goes without its fences goes without the indent or `>` they stand at too.
    words += code && node.type === 'code' ? before.replace(/(^|\n)[ \t>]*$/, '$1') : before;
    words += `\u0001${held.push(code ? code(node) : text.slice(start.offset, end.offset)) - 1}\u0001`;
    at = end.offset;
  }
  return change(words + text.slice(at)).replace(/\u0001(\d+)\u0001/g, (_place, i: string) => held[Number(i)]);
}

/**
 * Strip citation markers like [1], [2] etc. and remove markdown formatting; code keeps its text as it is.
 * `isCitation` says which numbers are citations: without it, every one outside code.
 * Returns plain text suitable for clipboard copy.
 */
export function stripMarkdownAndCitations(text: string, isCitation: (n: number) => boolean = () => true): string {
  const strip = (words: string) =>
    words
      // Remove citation markers e.g. [1], [2], with the link a stored answer gives them
      .replace(/\s*\[{1,2}(\d+)\]{1,2}(?:\((?:[^()\n]|\([^()\n]*\))*\))?/g, (marker, n: string) =>
        isCitation(Number(n)) ? '' : marker,
      )
      // Remove heading markers
      .replace(/^#{1,6}\s+/gm, '')
      // Remove bold/italic markers, one inside the other too; a star with a space beside it is a sum's
      .replace(/(\*{1,3})(?=\S)(.*?\S)\1/g, '$2')
      .replace(/(\*{1,2})(?=\S)(.*?\S)\1/g, '$2')
      // Remove links, keep text
      .replace(/\[([^\]]+)\]\([^)]+\)/g, '$1')
      // Remove horizontal rules
      .replace(/^---+$/gm, '')
      // Collapse multiple newlines
      .replace(/\n{3,}/g, '\n\n')
      .trim();
  // A span may run over a line's end, which the page shows as a space.
  return outsideCode(text, strip, ({ type, value }) => (type === 'code' ? value : value.replace(/\r?\n/g, ' ').trim()));
}
