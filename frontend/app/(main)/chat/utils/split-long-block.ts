import { advanceFenceState, createFenceState } from './repair-streaming-markdown';

/** A part of a long block, in letters: about what the markdown pipeline takes well under a frame for. */
export const LONG_BLOCK_PART_CHARS = 2000;

const ITEM = /^(?:([-*+])|\d{1,9}([.)]))( +)(?=\S)/;
const THEMATIC_BREAK = /^([-*])(?:[ \t]*\1){2,}[ \t]*$/;
const TASK = /^\[[ xX]\][ \t]/;
const TABLE_RULE = /^\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)*\|?[ \t]*$/;
/** HTML other than a line break can open in one item or cell and close in another: such a block stays whole. */
const HTML = /<(?!br *\/?>)[/!a-zA-Z]/i;
/**
 * A last line that may still become an item's (`-`, `10`), or goes on with the one above it: what the text looks like
 * for a moment while its next item is being written.
 */
const UNFINISHED_LINE = /^(?:[-*+]$|[^\s#>`~|*_+=<-])/;

/** How many cells a table line has; one written `\|` belongs to its cell. */
const cells = (line: string): number => line.trim().replace(/\\\|/g, '').replace(/^\||\|$/g, '').split('|').length;

const withoutEnd = (lines: string[]): string[] => {
  let end = lines.length;
  while (end > 0 && !lines[end - 1].trim()) end -= 1;
  return lines.slice(0, end);
};

/**
 * `units` in groups of about `LONG_BLOCK_PART_CHARS`, each with at least `least` of them. A group once full stays as it
 * is while more units come.
 */
function grouped(units: string[], least = 1): string[] {
  const parts: string[][] = [[]];
  let size = 0;
  units.forEach((unit, i) => {
    const full = size >= LONG_BLOCK_PART_CHARS && parts[parts.length - 1].length >= least;
    if (full && units.length - i >= least) {
      parts.push([]);
      size = 0;
    }
    parts[parts.length - 1].push(unit);
    size += unit.length;
  });
  return parts.map((part) => part.join('\n'));
}

/**
 * One list and nothing else, by its top-level items: each starts at the line's start with the same marker, and its
 * other lines are indented under it. Null for anything else, and for a list whose items may be spaced apart (a blank
 * line under some of them only): what one item draws then depends on the others.
 */
function listItems(lines: string[]): { items: string[]; spaced: boolean } | null {
  const first = ITEM.exec(lines[0] ?? '');
  if (!first) return null;
  const items: string[][] = [];
  let indent = 0;
  let fence = createFenceState();
  let blankBefore = 0;
  let blankInside = false;
  let blank = false;
  for (const [i, line] of lines.entries()) {
    if (!line.trim()) {
      // A blank line in a code block is the code's.
      if (!fence.inFence) blank = true;
      items[items.length - 1].push(line);
      continue;
    }
    const marker = ITEM.exec(line);
    if (marker) {
      // Another marker starts another list; a fence still open here is closed by the item's end, which the scan cannot tell.
      if (marker[1] !== first[1] || marker[2] !== first[2] || fence.inFence || THEMATIC_BREAK.test(line)) return null;
      if (TASK.test(line.slice(marker[0].length)) || marker[3].length > 4) return null;
      if (blank) blankBefore += 1;
      indent = marker[0].length;
      items.push([line]);
    } else {
      const unfinished = i === lines.length - 1 && !blank && !fence.inFence && UNFINISHED_LINE.test(line);
      if (!unfinished && !line.startsWith(' '.repeat(indent))) return null;
      if (blank) blankInside = true;
      items[items.length - 1].push(line);
    }
    blank = false;
    fence = advanceFenceState(fence, line);
  }
  const tight = blankBefore === 0 && !blankInside;
  if (!tight && blankBefore !== items.length - 1) return null;
  return { items: items.map((item) => item.join('\n')), spaced: !tight };
}

/**
 * The parts of a block that is one list or one table: drawn one after the other in the first one's list or table, they
 * look the same as the whole. Null for any other block. While a long one is written, a new word then parses and draws
 * its own part, not every item or row before it. A table's parts all have its head, for their cells to be read by.
 */
export function partsOfBlock(block: string): string[] | null {
  if (HTML.test(block) || block.includes('$$') || block.includes('\t')) return null;
  const lines = withoutEnd(block.split('\n'));
  if (lines[0]?.startsWith('|')) {
    const [head, rule = '', ...rows] = lines;
    if (!TABLE_RULE.test(rule) || cells(rule) !== cells(head) || !rows.every((line) => line.startsWith('|'))) return null;
    return grouped(rows).map((part) => [head, rule, part].join('\n'));
  }
  const list = listItems(lines);
  // Alone in its part, an item of a spaced list would not show that it is one.
  return list && grouped(list.items, list.spaced ? 2 : 1);
}

/** The opening line of fenced code whose language is a plain name, with what may stand after it. */
const CODE_FENCE = /^(`{3,}|~{3,})[ \t]*([\w+#.-]*)(?:[ \t][^`\n]*)?$/;
/** A line that may close fenced code: a run of one fence character, alone on the line. */
const CLOSING_FENCE = /^ {0,3}(`+|~+)[ \t]*$/gm;

/**
 * A block that is one piece of fenced code and nothing else: its language, and its text as the markdown pipeline hands
 * it on. Null for any other block, and for a formula, which that pipeline draws. While code is written, parsing all of
 * it again at every word costs more with every line, only to come back with the same text.
 */
export function codeOfBlock(block: string): { language: string; text: string } | null {
  const lineEnd = block.indexOf('\n');
  const open = lineEnd > 0 ? CODE_FENCE.exec(block.slice(0, lineEnd)) : null;
  // Characters the pipeline changes, or a pattern takes for the end of a line.
  if (!open || open[2] === 'math' || /[\0\r\u2028\u2029]/.test(block)) return null;
  const rest = block.slice(lineEnd + 1);
  // The first line that closes this fence: the same character, at least as many of it.
  let close: RegExpMatchArray | null = null;
  for (const line of rest.matchAll(CLOSING_FENCE)) {
    if (line[1][0] === open[1][0] && line[1].length >= open[1].length) {
      close = line;
      break;
    }
  }
  if (!close || close.index === undefined || /[^ \t\n]/.test(rest.slice(close.index + close[0].length))) return null;
  const text = rest.slice(0, close.index);
  return { language: open[2], text: text === '\n' ? '' : text };
}
