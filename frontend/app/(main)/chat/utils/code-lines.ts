import { refractor } from 'refractor/all';

/** A run of one line of code in one colour: the token classes that colour it, none for plain text. */
export interface CodePiece {
  classes: readonly string[];
  text: string;
}

export interface CodeLine {
  /** The whole line with its colours: two lines with the same key draw the same. */
  key: string;
  pieces: readonly CodePiece[];
  /** Its line break is inside no token (a block comment, a long string), so what follows can be coloured on its own. */
  open: boolean;
}

/** A code block's lines, and how far they are settled: while the code grows, only what is past that is coloured again. */
export interface CodeLines {
  language: string;
  /** The settled lines' text, line breaks included. */
  settled: string;
  lines: readonly CodeLine[];
  /** All of it was coloured in one go. Otherwise a token longer than what was coloured together can have wrong colours. */
  whole: boolean;
}

/** While the code grows, its last lines are coloured again with each word: at least this many, and at most twice as many. */
export const UNSETTLED_LINES = 30;

type CodeNode = { type: string; value?: string; properties?: { className?: unknown }; children?: CodeNode[] };

/** The coloured lines of `text`; plain ones for a language the highlighter doesn't know. */
function colourLines(text: string, language: string): CodeLine[] {
  let nodes: CodeNode[] = [{ type: 'text', value: text }];
  if (language && language !== 'text') {
    try {
      nodes = refractor.highlight(text, language).children as CodeNode[];
    } catch {
      // An unknown language keeps the one plain text.
    }
  }
  const lines: CodeLine[] = [];
  let pieces: CodePiece[] = [];
  let key = '';
  const add = (part: string, classes: readonly string[]) => {
    if (!part) return;
    pieces.push({ classes, text: part });
    key += `${classes.join('.')}\u0000${part}\u0000`;
  };
  const endLine = (open: boolean) => {
    lines.push({ key, pieces, open });
    pieces = [];
    key = '';
  };
  const walk = (node: CodeNode, classes: readonly string[], inToken: boolean) => {
    if (node.type !== 'text') {
      const own = Array.isArray(node.properties?.className) ? (node.properties.className as string[]) : [];
      const all = [...new Set([...classes, ...own])];
      for (const child of node.children ?? []) walk(child, all, true);
      return;
    }
    const parts = (node.value ?? '').split('\n');
    parts.forEach((part, i) => {
      if (i > 0) endLine(!inToken);
      add(part, classes);
    });
  };
  for (const node of nodes) walk(node, [], false);
  endLine(false);
  return lines;
}

/**
 * The coloured lines of `text`, which may go on from what `previous` holds. Code grows at its end a word at a time, and
 * colouring all of it each time costs more with every line; so the lines well above the end stay as they are, and only
 * the last ones are coloured again. With `whole` all of it is coloured in one go. A line that comes out the same keeps
 * its object, so what draws it can tell.
 */
export function codeLines(previous: CodeLines | null, text: string, language: string, whole = false): CodeLines {
  const goesOn = !whole && previous !== null && previous.language === language && text.startsWith(previous.settled);
  const settledLines = goesOn ? previous.settled.split('\n').length - 1 : 0;
  const settledText = goesOn ? previous.settled : '';
  const rest = text.slice(settledText.length);
  const coloured = colourLines(rest, language);
  const lines = [
    ...(goesOn ? previous.lines.slice(0, settledLines) : []),
    ...coloured.map((line, i) => {
      const old = previous?.lines[settledLines + i];
      return old && old.key === line.key && old.open === line.open ? old : line;
    }),
  ];

  // Once twice as many lines are unsettled as have to be, those above the last `UNSETTLED_LINES` settle, up to a line
  // break where colouring can start anew.
  let settle = -1;
  if (coloured.length > UNSETTLED_LINES * 2) {
    settle = coloured.length - 1 - UNSETTLED_LINES;
    while (settle >= 0 && !coloured[settle].open) settle -= 1;
  }
  let end = 0;
  for (let i = 0; i <= settle; i += 1) end = rest.indexOf('\n', end) + 1;
  return { language, settled: settledText + rest.slice(0, end), lines, whole: !goesOn || settledLines === 0 };
}
